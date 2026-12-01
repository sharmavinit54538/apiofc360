"""Isolated PostgreSQL 18 regression & security tests for the AI Analytics Center module."""

from __future__ import annotations

import shutil
import socket
import subprocess
import tempfile
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.attendance.models.attendance import Attendance, AttendanceState
from app.core.config import settings
from app.core.field_encryption import ENCRYPTED_VALUE_PREFIX
from app.core.security import create_access_token, hash_password
from app.db.base import Base, tenant_id_ctx
from app.db.database import get_db_session
from app.main import app as fastapi_app
import app.models  # noqa: F401
from app.models.company import Company
from app.models.department import Department
from app.models.employee import Employee
from app.models.employee_risk import EmployeeRiskAssessment
from app.models.employee_skill import EmployeeSkill
from app.models.payroll import ComplianceObligation, OvertimeEntry, PayrollRun, Payslip
from app.models.payroll_models import PayrollPeriod, VariableInput
from app.models.productivity import EmployeeProductivityLog
from app.models.recruitment import Job, JobSkill
from app.models.user import OFFICIAL_SUPER_ADMIN_EMAIL, User, UserRole
from app.models.wellness import EmployeeWellnessLog
from app.schemas.ai_hub.analytics_center import (
    AnalyzeAnalyticsResult,
    AnalyticsCenterOverview,
    AttritionAnalysisResponse,
    DiversityAnalysisResponse,
    ExecutiveSummaryResponse as AiHubExecutiveSummaryResponse,
)
from app.schemas.analytics_center import (
    AnalyticsDashboardData,
    AnalyticsKPIsResponse,
    AttritionPredictionResponse,
    ComplianceAnalyticsResponse,
    ExecutiveSummaryResponse,
    HeadcountForecastResponse,
    HealthAnalyticsResponse,
    HiringDemandResponse,
    PayrollTrendResponse,
    PerformanceAnalyticsResponse,
    RecruitmentAnalyticsResponse,
    SkillGapResponse,
    WorkforceAnalyticsResponse,
)

pytestmark = pytest.mark.asyncio

PG_BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")
KEY_NEW = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
UNCONFIGURED_CIPHERTEXT = f"{ENCRYPTED_VALUE_PREFIX}0eb07e19bb3a:deadbeef:deadbeef"

# Known hardcoded mock values that must NEVER be returned for empty/unmatched data
LEGACY_MOCK_STRINGS = ("+2.4%", "92.4", "28.0", "88.5", "96.0", "92.5", "86.5", "93.5")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _pg_ctl(pgdata: Path, args: list[str], *, check: bool = True) -> None:
    subprocess.run(
        [str(PG_BIN / "pg_ctl.exe"), "-D", str(pgdata), *args],
        check=check,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest_asyncio.fixture(scope="module")
async def pg_cluster_info():
    if not (PG_BIN / "initdb.exe").exists():
        pytest.skip("PostgreSQL 18 binaries not available for isolated PG test cluster")

    port = _free_port()
    tmp_dir = Path(tempfile.mkdtemp(prefix="pg_analytics_center_"))
    pgdata = tmp_dir / "pgdata"
    logfile = tmp_dir / "pg.log"
    db_name = "ofc360_analytics_center_test"

    subprocess.run(
        [str(PG_BIN / "initdb.exe"), "-D", str(pgdata), "-U", "postgres", "-A", "trust", "--encoding=UTF8", "-N"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _pg_ctl(pgdata, ["-l", str(logfile), "-o", f"-p {port} -F", "start"], check=True)
    try:
        subprocess.run(
            [str(PG_BIN / "createdb.exe"), "-h", "127.0.0.1", "-p", str(port), "-U", "postgres", db_name],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        url = f"postgresql+asyncpg://postgres:postgres@127.0.0.1:{port}/{db_name}"
        eng = create_async_engine(url, poolclass=NullPool)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await eng.dispose()
        yield {"url": url, "port": port}
    finally:
        _pg_ctl(pgdata, ["stop", "-m", "immediate"], check=False)
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest_asyncio.fixture
async def pg_ctx(pg_cluster_info, monkeypatch):
    monkeypatch.setattr(settings, "FIELD_ENCRYPTION_KEY", SecretStr(KEY_NEW))
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY", KEY_NEW)

    eng = create_async_engine(pg_cluster_info["url"], pool_size=5, max_overflow=5)
    sf = async_sessionmaker(eng, expire_on_commit=False, class_=AsyncSession)

    async def _override_get_db():
        async with sf() as s:
            try:
                yield s
            finally:
                tenant_id_ctx.set(None)

    fastapi_app.dependency_overrides[get_db_session] = _override_get_db
    try:
        async with sf() as s:
            yield s, eng
    finally:
        fastapi_app.dependency_overrides.pop(get_db_session, None)
        tenant_id_ctx.set(None)
        await eng.dispose()


async def _make_user(
    session: AsyncSession,
    *,
    company_id: uuid.UUID | None,
    role: UserRole | str,
    name: str,
    email: str | None = None,
) -> User:
    role_val = role.value if hasattr(role, "value") else str(role)
    u = User(
        id=uuid.uuid4(),
        company_id=company_id,
        name=name,
        email=email or f"{name.lower().replace(' ', '.')}.{uuid.uuid4().hex[:6]}@analytics.test",
        phone=f"9{uuid.uuid4().int % 10**9:09d}",
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
        is_verified=True,
        is_deleted=False,
        account_status="ACTIVE",
        role=role_val,
    )
    session.add(u)
    await session.flush()
    return u


def _auth_headers(user: User, role_override: str | None = None) -> dict[str, str]:
    role_str = role_override or (user.role.value if hasattr(user.role, "value") else str(user.role))
    tok = create_access_token(
        subject=str(user.id),
        claims={
            "role": role_str,
            "company_id": str(user.company_id) if user.company_id else None,
            "email": user.email,
        },
    )
    return {"Authorization": f"Bearer {tok}"}


async def _make_employee(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    first_name: str,
    last_name: str,
    department: str = "Engineering",
    department_id: uuid.UUID | None = None,
    designation: str = "Engineer",
    role: str = "employee",
    gender: str | None = None,
    user_id: uuid.UUID | None = None,
    manager_id: uuid.UUID | None = None,
    joining_date: date | None = None,
    status: str = "ACTIVE",
) -> Employee:
    emp = Employee(
        id=uuid.uuid4(),
        company_id=company_id,
        user_id=user_id,
        employee_id=f"EMP-{uuid.uuid4().hex[:6].upper()}",
        first_name=first_name,
        last_name=last_name,
        personal_email=f"{first_name.lower()}.{uuid.uuid4().hex[:6]}@corp.test",
        phone=f"9{uuid.uuid4().int % 10**9:09d}",
        department=department,
        department_id=department_id,
        designation=designation,
        role=role,
        gender=gender,
        manager_id=manager_id,
        reporting_manager_id=manager_id,
        status=status,
        joining_date=joining_date or (date.today() - timedelta(days=90)),
    )
    session.add(emp)
    await session.flush()
    return emp


def _prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


async def test_01_empty_company_returns_no_data_without_crash_or_mocks(pg_ctx):
    """Newly registered empty company returns 200 across all Analytics Center endpoints without NoneType errors or mock numbers."""
    session, _ = pg_ctx
    cid = uuid.uuid4()
    session.add(Company(id=cid, name="Brand New Empty Co"))
    await session.flush()
    hr = await _make_user(session, company_id=cid, role=UserRole.HR_ADMIN, name="Empty HR")
    await session.commit()

    headers = _auth_headers(hr)
    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        r_dash = await client.get("/api/v1/ai/analytics/dashboard", headers=headers)
        assert r_dash.status_code == 200, r_dash.text
        dash_payload = r_dash.json()
        assert dash_payload["success"] is True
        dash = AnalyticsDashboardData.model_validate(dash_payload["data"])
        assert dash.has_data is False
        assert dash.hasData is False
        assert dash.summary.totalInsights == 0
        assert dash.headcountForecast == []
        assert dash.hiringDemand == []
        assert dash.payrollTrend == []
        assert dash.skillGap == []
        assert dash.employeeHealth["wellbeingScore"] is None
        assert dash.compliance["complianceScore"] is None
        assert dash.attrition["flightRiskScore"] is None

        kpi_by_key = {k["key"]: k for k in dash.kpis}
        assert kpi_by_key["active_employees"]["value"] == 0
        assert kpi_by_key["open_positions"]["value"] == 0
        for metric_key in ("workforce_health", "attrition_risk", "hiring_efficiency", "payroll_health", "compliance_score"):
            assert kpi_by_key[metric_key]["value"] is None
            assert kpi_by_key[metric_key]["available"] is False
            assert kpi_by_key[metric_key]["trend"] == "NO_DATA"

        raw_text = r_dash.text
        for mock_val in LEGACY_MOCK_STRINGS:
            assert mock_val not in raw_text

        r_kpis = await client.get("/api/v1/ai/analytics/kpis", headers=headers)
        assert r_kpis.status_code == 200, r_kpis.text
        kpis = AnalyticsKPIsResponse.model_validate(r_kpis.json()["data"])
        assert kpis.workforce_health_score is None
        assert kpis.payroll_health_pct is None
        assert kpis.active_employees == 0

        schema_checks: list[tuple[str, Any]] = [
            ("/api/v1/ai/analytics/headcount-forecast", HeadcountForecastResponse),
            ("/api/v1/ai/analytics/hiring-demand", HiringDemandResponse),
            ("/api/v1/ai/analytics/payroll-trend", PayrollTrendResponse),
            ("/api/v1/ai/analytics/skill-gap", SkillGapResponse),
            ("/api/v1/ai/analytics/recruitment", RecruitmentAnalyticsResponse),
            ("/api/v1/ai/analytics/performance", PerformanceAnalyticsResponse),
            ("/api/v1/ai/analytics/workforce", WorkforceAnalyticsResponse),
            ("/api/v1/ai/analytics/health", HealthAnalyticsResponse),
            ("/api/v1/ai/analytics/compliance", ComplianceAnalyticsResponse),
            ("/api/v1/ai/analytics/attrition", AttritionPredictionResponse),
            ("/api/v1/ai/analytics/summary", ExecutiveSummaryResponse),
            ("/api/v1/ai-hub/analytics-center", AnalyticsCenterOverview),
            ("/api/v1/ai-hub/analytics-center/attrition", AttritionAnalysisResponse),
            ("/api/v1/ai-hub/analytics-center/diversity", DiversityAnalysisResponse),
            ("/api/v1/ai-hub/analytics-center/executive-summary", AiHubExecutiveSummaryResponse),
        ]
        for path, model_cls in schema_checks:
            resp = await client.get(path, headers=headers)
            assert resp.status_code == 200, f"{path} failed on empty co: {resp.text}"
            model_cls.model_validate(resp.json()["data"])


async def test_02_company_without_payroll_records(pg_ctx):
    """Company with employees and attendance but zero payroll records returns honest no-data payroll state."""
    session, _ = pg_ctx
    cid = uuid.uuid4()
    session.add(Company(id=cid, name="No Payroll Co"))
    await session.flush()
    hr = await _make_user(session, company_id=cid, role=UserRole.HR_ADMIN, name="NoPay HR")
    emp = await _make_employee(session, company_id=cid, first_name="Asha", last_name="Verma")
    session.add(
        Attendance(
            id=uuid.uuid4(),
            company_id=cid,
            employee_id=emp.id,
            date=date.today(),
            check_in_time=datetime.now(timezone.utc),
            status="Present",
            attendance_state=AttendanceState.CHECKED_OUT.value,
        )
    )
    await session.commit()

    headers = _auth_headers(hr)
    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        r_pay = await client.get("/api/v1/ai/analytics/payroll-trend", headers=headers)
        assert r_pay.status_code == 200, r_pay.text
        pay = PayrollTrendResponse.model_validate(r_pay.json()["data"])
        assert pay.monthly_payroll_cost == 0.0
        assert pay.overtime_cost == 0.0
        assert pay.payroll_health_pct is None
        assert pay.trend == []

        r_dash = await client.get("/api/v1/ai/analytics/dashboard", headers=headers)
        assert r_dash.status_code == 200, r_dash.text
        dash = AnalyticsDashboardData.model_validate(r_dash.json()["data"])
        assert dash.has_data is True
        assert dash.payrollTrend == []
        kpi_map = {k["key"]: k for k in dash.kpis}
        assert kpi_map["workforce_health"]["value"] == 100.0
        assert kpi_map["payroll_health"]["value"] is None
        assert kpi_map["payroll_health"]["available"] is False


async def test_03_valid_payroll_deduplicated_overtime_and_missing_overtime(pg_ctx):
    """Valid payroll & overtime joins PayrollRun + OvertimeEntry + VariableInput without Payslip.overtime_amount error."""
    session, _ = pg_ctx
    today = date.today()
    cur_y, cur_m = today.year, today.month
    prev_y, prev_m = _prev_month(cur_y, cur_m)

    # Company 1: multi-month payroll + OvertimeEntry + synced & standalone VariableInput
    cid1 = uuid.uuid4()
    session.add(Company(id=cid1, name="Full Payroll Co"))
    await session.flush()
    hr1 = await _make_user(session, company_id=cid1, role=UserRole.HR_ADMIN, name="Pay HR 1")
    e1 = await _make_employee(session, company_id=cid1, first_name="Rohan", last_name="Das")
    e2 = await _make_employee(session, company_id=cid1, first_name="Meera", last_name="Sen")

    run_prev = PayrollRun(
        id=uuid.uuid4(),
        company_id=cid1,
        period_month=prev_m,
        period_year=prev_y,
        status="FINALIZED",
        total_employees=2,
        total_gross=Decimal("100000.00"),
        total_deductions=Decimal("10000.00"),
        total_net=Decimal("90000.00"),
    )
    run_curr = PayrollRun(
        id=uuid.uuid4(),
        company_id=cid1,
        period_month=cur_m,
        period_year=cur_y,
        status="FINALIZED",
        total_employees=2,
        total_gross=Decimal("120000.00"),
        total_deductions=Decimal("12000.00"),
        total_net=Decimal("108000.00"),
    )
    session.add_all([run_prev, run_curr])
    await session.flush()

    session.add_all([
        Payslip(
            id=uuid.uuid4(),
            company_id=cid1,
            payroll_run_id=run_prev.id,
            employee_id=e1.id,
            payslip_number=f"PAY-{prev_y}{prev_m:02d}-{uuid.uuid4().hex[:6]}",
            period_month=prev_m,
            period_year=prev_y,
            total_days_in_month=30,
            paid_days=Decimal("30.0"),
            gross_earnings=Decimal("60000.00"),
            total_deductions=Decimal("6000.00"),
            net_pay=Decimal("54000.00"),
        ),
        Payslip(
            id=uuid.uuid4(),
            company_id=cid1,
            payroll_run_id=run_prev.id,
            employee_id=e2.id,
            payslip_number=f"PAY-{prev_y}{prev_m:02d}-{uuid.uuid4().hex[:6]}",
            period_month=prev_m,
            period_year=prev_y,
            total_days_in_month=30,
            paid_days=Decimal("30.0"),
            gross_earnings=Decimal("40000.00"),
            total_deductions=Decimal("4000.00"),
            net_pay=Decimal("36000.00"),
        ),
        Payslip(
            id=uuid.uuid4(),
            company_id=cid1,
            payroll_run_id=run_curr.id,
            employee_id=e1.id,
            payslip_number=f"PAY-{cur_y}{cur_m:02d}-{uuid.uuid4().hex[:6]}",
            period_month=cur_m,
            period_year=cur_y,
            total_days_in_month=30,
            paid_days=Decimal("30.0"),
            gross_earnings=Decimal("70000.00"),
            total_deductions=Decimal("7000.00"),
            net_pay=Decimal("63000.00"),
        ),
        Payslip(
            id=uuid.uuid4(),
            company_id=cid1,
            payroll_run_id=run_curr.id,
            employee_id=e2.id,
            payslip_number=f"PAY-{cur_y}{cur_m:02d}-{uuid.uuid4().hex[:6]}",
            period_month=cur_m,
            period_year=cur_y,
            total_days_in_month=30,
            paid_days=Decimal("30.0"),
            gross_earnings=Decimal("50000.00"),
            total_deductions=Decimal("5000.00"),
            net_pay=Decimal("45000.00"),
        ),
    ])

    period_curr = PayrollPeriod(
        id=uuid.uuid4(),
        company_id=cid1,
        name=f"Period {cur_y}-{cur_m:02d}",
        start_date=date(cur_y, cur_m, 1),
        end_date=date(cur_y, cur_m, 28),
        pay_date=date(cur_y, cur_m, 28),
        period_month=cur_m,
        period_year=cur_y,
        status="CLOSED",
    )
    session.add(period_curr)
    await session.flush()

    session.add_all([
        OvertimeEntry(
            id=uuid.uuid4(),
            company_id=cid1,
            employee_id=e1.id,
            period_month=prev_m,
            period_year=prev_y,
            ot_hours=Decimal("5.0"),
            ot_rate_per_hour=Decimal("400.00"),
            ot_amount=Decimal("2000.00"),
            status="PUSHED",
        ),
        OvertimeEntry(
            id=uuid.uuid4(),
            company_id=cid1,
            employee_id=e1.id,
            period_month=cur_m,
            period_year=cur_y,
            ot_hours=Decimal("10.0"),
            ot_rate_per_hour=Decimal("400.00"),
            ot_amount=Decimal("4000.00"),
            status="PUSHED",
        ),
        # Synced mirror from HR_PORTAL -> must NOT double-count 4000.00!
        VariableInput(
            id=uuid.uuid4(),
            company_id=cid1,
            employee_id=e1.id,
            period_id=period_curr.id,
            type="overtime",
            amount_paise=400000,
            units=Decimal("10.0"),
            description="Synced OT entry",
            status="APPROVED",
            source="HR_PORTAL",
        ),
        # Distinct standalone OT variable input -> SHOULD add 1500.00
        VariableInput(
            id=uuid.uuid4(),
            company_id=cid1,
            employee_id=e2.id,
            period_id=period_curr.id,
            type="overtime",
            amount_paise=150000,
            units=Decimal("3.0"),
            description="Weekend on-call OT",
            status="APPROVED",
            source=None,
        ),
    ])

    # Company 2: valid payslips, ZERO overtime records
    cid2 = uuid.uuid4()
    session.add(Company(id=cid2, name="Zero Overtime Payroll Co"))
    await session.flush()
    hr2 = await _make_user(session, company_id=cid2, role=UserRole.HR_ADMIN, name="Pay HR 2")
    e_co2 = await _make_employee(session, company_id=cid2, first_name="Kavita", last_name="Nair")
    run_co2 = PayrollRun(
        id=uuid.uuid4(),
        company_id=cid2,
        period_month=cur_m,
        period_year=cur_y,
        status="FINALIZED",
        total_employees=1,
        total_gross=Decimal("50000.00"),
        total_deductions=Decimal("5000.00"),
        total_net=Decimal("45000.00"),
    )
    session.add(run_co2)
    await session.flush()
    session.add(
        Payslip(
            id=uuid.uuid4(),
            company_id=cid2,
            payroll_run_id=run_co2.id,
            employee_id=e_co2.id,
            payslip_number=f"PAY-{cur_y}{cur_m:02d}-{uuid.uuid4().hex[:6]}",
            period_month=cur_m,
            period_year=cur_y,
            total_days_in_month=30,
            paid_days=Decimal("30.0"),
            gross_earnings=Decimal("50000.00"),
            total_deductions=Decimal("5000.00"),
            net_pay=Decimal("45000.00"),
        )
    )
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        r1 = await client.get("/api/v1/ai/analytics/payroll-trend", headers=_auth_headers(hr1))
        assert r1.status_code == 200, r1.text
        pay1 = PayrollTrendResponse.model_validate(r1.json()["data"])
        assert len(pay1.trend) == 2
        assert pay1.monthly_payroll_cost == 120000.0
        # 4000 (OvertimeEntry) + 1500 (un-synced VariableInput), NOT 4000 + 4000 + 1500
        assert pay1.overtime_cost == 5500.0
        assert pay1.payroll_health_pct is not None
        assert pay1.trend[-1].payroll_cost == 120000.0
        assert pay1.trend[-1].overtime_cost == 5500.0

        r_dash1 = await client.get("/api/v1/ai/analytics/dashboard", headers=_auth_headers(hr1))
        assert r_dash1.status_code == 200, r_dash1.text
        dash1 = AnalyticsDashboardData.model_validate(r_dash1.json()["data"])
        kpi_map1 = {k["key"]: k for k in dash1.kpis}
        assert kpi_map1["payroll_health"]["available"] is True
        assert kpi_map1["payroll_health"]["trend"] in ("UP", "DOWN", "STABLE")

        r2 = await client.get("/api/v1/ai/analytics/payroll-trend", headers=_auth_headers(hr2))
        assert r2.status_code == 200, r2.text
        pay2 = PayrollTrendResponse.model_validate(r2.json()["data"])
        assert pay2.monthly_payroll_cost == 50000.0
        assert pay2.overtime_cost == 0.0
        assert len(pay2.trend) == 1
        assert pay2.trend[-1].overtime_cost == 0.0


async def test_04_workforce_health_none_vs_legitimate_zero(pg_ctx):
    """None workforce health returns null safely; legitimate 0.0 workforce health is preserved as 0.0 (never replaced)."""
    session, _ = pg_ctx
    cid_none = uuid.uuid4()
    cid_zero = uuid.uuid4()
    session.add_all([Company(id=cid_none, name="Health None Co"), Company(id=cid_zero, name="Health Zero Co")])
    await session.flush()

    hr_none = await _make_user(session, company_id=cid_none, role=UserRole.HR_ADMIN, name="Health None HR")
    await _make_employee(session, company_id=cid_none, first_name="Sonia", last_name="Roy")

    hr_zero = await _make_user(session, company_id=cid_zero, role=UserRole.HR_ADMIN, name="Health Zero HR")
    emp_z = await _make_employee(session, company_id=cid_zero, first_name="Tarun", last_name="Gill")
    session.add(
        Attendance(
            id=uuid.uuid4(),
            company_id=cid_zero,
            employee_id=emp_z.id,
            date=date.today(),
            check_in_time=datetime.now(timezone.utc),
            status="Absent",
            attendance_state=AttendanceState.CHECKED_OUT.value,
        )
    )
    session.add(
        EmployeeProductivityLog(
            id=uuid.uuid4(),
            employee_id=emp_z.id,
            focus_score=Decimal("0.00"),
            deep_work_hours=Decimal("0.00"),
            idle_hours=Decimal("8.00"),
            meeting_hours=Decimal("0.00"),
            tasks_completed_count=0,
            recorded_date=date.today(),
        )
    )
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        # 1. None health (active employee but no operational signals)
        r_none = await client.get("/api/v1/ai/analytics/dashboard", headers=_auth_headers(hr_none))
        assert r_none.status_code == 200, r_none.text
        d_none = AnalyticsDashboardData.model_validate(r_none.json()["data"])
        k_none = {k["key"]: k for k in d_none.kpis}
        assert k_none["active_employees"]["value"] == 1
        assert k_none["workforce_health"]["value"] is None
        assert k_none["workforce_health"]["available"] is False

        r_wf_none = await client.get("/api/v1/ai/analytics/workforce", headers=_auth_headers(hr_none))
        assert r_wf_none.status_code == 200
        wf_none = WorkforceAnalyticsResponse.model_validate(r_wf_none.json()["data"])
        assert wf_none.workforce_health is None

        # 2. Legitimate zero health preserved accurately
        r_zero = await client.get("/api/v1/ai/analytics/dashboard", headers=_auth_headers(hr_zero))
        assert r_zero.status_code == 200, r_zero.text
        d_zero = AnalyticsDashboardData.model_validate(r_zero.json()["data"])
        k_zero = {k["key"]: k for k in d_zero.kpis}
        assert k_zero["workforce_health"]["value"] == 0.0
        assert k_zero["workforce_health"]["available"] is True

        r_kpis_zero = await client.get("/api/v1/ai/analytics/kpis", headers=_auth_headers(hr_zero))
        assert r_kpis_zero.status_code == 200, r_kpis_zero.text
        kpis_zero = AnalyticsKPIsResponse.model_validate(r_kpis_zero.json()["data"])
        assert kpis_zero.workforce_health_score == 0.0
        assert kpis_zero.productivity_index == 0.0
        assert kpis_zero.organization_efficiency == 0.0


async def test_05_date_range_validation_and_post_simulation(pg_ctx):
    """Invalid dates and presets return HTTP 422; valid filters and POST generate/predict/analyze return 200."""
    session, _ = pg_ctx
    cid = uuid.uuid4()
    session.add(Company(id=cid, name="Filter Validation Co"))
    await session.flush()
    hr = await _make_user(session, company_id=cid, role=UserRole.HR_ADMIN, name="Filter HR")
    dept = Department(
        id=uuid.uuid4(),
        company_id=cid,
        department_code="ENG",
        department_name="Engineering",
        normalized_code="eng",
        normalized_name="engineering",
        location="Bengaluru",
    )
    session.add(dept)
    await session.flush()
    await _make_employee(
        session,
        company_id=cid,
        first_name="Nidhi",
        last_name="Sharma",
        department="Engineering",
        department_id=dept.id,
    )
    await session.commit()

    headers = _auth_headers(hr)
    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        invalid_gets = [
            "/api/v1/ai/analytics/dashboard?start_date=2026-06-15&end_date=2026-06-01",
            "/api/v1/ai/analytics/dashboard?date_range=not_a_range",
            "/api/v1/ai/analytics/dashboard?date_range=2026-06-15:2026-06-01",
            "/api/v1/ai/analytics/dashboard?date_range=",
            "/api/v1/ai/analytics/payroll-trend?date_range=invalid",
            "/api/v1/ai-hub/analytics-center?start_date=2026-09-10&end_date=2026-09-01",
        ]
        for path in invalid_gets:
            r = await client.get(path, headers=headers)
            assert r.status_code == 422, f"Expected 422 for {path}, got {r.status_code}: {r.text}"

        r_bad_gen = await client.post(
            "/api/v1/ai/analytics/generate",
            headers=headers,
            json={"date_range": "bad_preset"},
        )
        assert r_bad_gen.status_code == 422

        for bad_months in (0, 25):
            r_bad_pred = await client.post(
                "/api/v1/ai/analytics/predict",
                headers=headers,
                json={"forecast_months": bad_months},
            )
            assert r_bad_pred.status_code == 422

        r_bad_analyze = await client.post(
            "/api/v1/ai-hub/analytics-center/analyze",
            headers=headers,
            json={"category": "workforce", "timeframe": "bogus_timeframe", "filters": {}},
        )
        assert r_bad_analyze.status_code == 422

        # Valid presets and ISO range
        for path in (
            "/api/v1/ai/analytics/dashboard?date_range=30d",
            "/api/v1/ai/analytics/dashboard?date_range=this_month",
            "/api/v1/ai/analytics/dashboard?start_date=2026-01-01&end_date=2026-12-31",
        ):
            r_ok = await client.get(path, headers=headers)
            assert r_ok.status_code == 200, r_ok.text

        r_gen = await client.post(
            "/api/v1/ai/analytics/generate",
            headers=headers,
            json={"date_range": "90d", "department_id": str(dept.id)},
        )
        assert r_gen.status_code == 200, r_gen.text
        AnalyticsDashboardData.model_validate(r_gen.json()["data"])

        r_pred = await client.post(
            "/api/v1/ai/analytics/predict",
            headers=headers,
            json={"forecast_months": 3, "department_id": str(dept.id)},
        )
        assert r_pred.status_code == 200, r_pred.text
        pred = HeadcountForecastResponse.model_validate(r_pred.json()["data"])
        assert pred.current_headcount == 1
        assert len(pred.forecast) == 3

        r_analyze = await client.post(
            "/api/v1/ai-hub/analytics-center/analyze",
            headers=headers,
            json={"category": "workforce", "timeframe": "30d", "filters": {"department": "Engineering"}},
        )
        assert r_analyze.status_code == 200, r_analyze.text
        res_an = AnalyzeAnalyticsResult.model_validate(r_analyze.json()["data"])
        assert res_an.metrics["activeEmployees"] == 1


async def test_06_rbac_hierarchy_payroll_redaction_and_cross_tenant_isolation(pg_ctx):
    """Enforces 401/403 RBAC, manager hierarchy scope & payroll redaction, Super Admin targeting, and strict tenant isolation."""
    session, _ = pg_ctx
    cid_a = uuid.uuid4()
    cid_b = uuid.uuid4()
    session.add_all([Company(id=cid_a, name="Tenant Alpha"), Company(id=cid_b, name="Tenant Beta")])
    await session.flush()

    hr_a = await _make_user(session, company_id=cid_a, role=UserRole.HR_ADMIN, name="HR Alpha")
    exec_a = await _make_user(session, company_id=cid_a, role=UserRole.EXECUTIVE, name="Exec Alpha")
    mgr_a = await _make_user(session, company_id=cid_a, role=UserRole.MANAGER, name="Manager Alpha")
    emp_u = await _make_user(session, company_id=cid_a, role=UserRole.EMPLOYEE, name="Employee Alpha")
    it_u = await _make_user(session, company_id=cid_a, role=UserRole.IT_ADMIN, name="IT Alpha")
    intern_u = await _make_user(session, company_id=cid_a, role=UserRole.INTERN, name="Intern Alpha")
    super_admin = await _make_user(
        session,
        company_id=None,
        role=UserRole.SUPER_ADMIN,
        name="Super Admin",
        email=OFFICIAL_SUPER_ADMIN_EMAIL,
    )
    hr_b = await _make_user(session, company_id=cid_b, role=UserRole.HR_ADMIN, name="HR Beta")

    # Tenant Alpha workforce: Manager + 1 direct report + 1 peer outside manager's subtree
    emp_mgr = await _make_employee(
        session,
        company_id=cid_a,
        first_name="Arjun",
        last_name="Boss",
        department="Engineering",
        role="manager",
        gender="Male",
        user_id=mgr_a.id,
    )
    emp_sub = await _make_employee(
        session,
        company_id=cid_a,
        first_name="Divya",
        last_name="Subordinate",
        department="Engineering",
        gender="Female",
        manager_id=emp_mgr.id,
    )
    emp_peer = await _make_employee(
        session,
        company_id=cid_a,
        first_name="Karan",
        last_name="Peer",
        department="Sales",
        gender="Male",
    )

    # Tenant Beta workforce + distinct payroll + compliance + job
    emp_b = await _make_employee(
        session,
        company_id=cid_b,
        first_name="Secret",
        last_name="BetaPerson",
        department="Finance",
        gender="Female",
    )

    # Add legacy unconfigured ciphertext PII on Company A to ensure /diversity never decrypts PII columns
    await session.execute(
        text("UPDATE employees SET pan_number = :c, aadhaar_number = :c WHERE company_id = :cid"),
        {"c": UNCONFIGURED_CIPHERTEXT, "cid": cid_a},
    )

    today = date.today()
    run_a = PayrollRun(
        id=uuid.uuid4(),
        company_id=cid_a,
        period_month=today.month,
        period_year=today.year,
        status="FINALIZED",
        total_employees=3,
        total_gross=Decimal("150000.00"),
        total_net=Decimal("135000.00"),
    )
    run_b = PayrollRun(
        id=uuid.uuid4(),
        company_id=cid_b,
        period_month=today.month,
        period_year=today.year,
        status="FINALIZED",
        total_employees=1,
        total_gross=Decimal("999000.00"),
        total_net=Decimal("900000.00"),
    )
    session.add_all([run_a, run_b])
    await session.flush()

    session.add_all([
        Payslip(
            id=uuid.uuid4(),
            company_id=cid_a,
            payroll_run_id=run_a.id,
            employee_id=emp_sub.id,
            payslip_number=f"PAY-A1-{uuid.uuid4().hex[:6]}",
            period_month=today.month,
            period_year=today.year,
            total_days_in_month=30,
            paid_days=Decimal("30.0"),
            gross_earnings=Decimal("70000.00"),
            total_deductions=Decimal("7000.00"),
            net_pay=Decimal("63000.00"),
        ),
        Payslip(
            id=uuid.uuid4(),
            company_id=cid_a,
            payroll_run_id=run_a.id,
            employee_id=emp_peer.id,
            payslip_number=f"PAY-A2-{uuid.uuid4().hex[:6]}",
            period_month=today.month,
            period_year=today.year,
            total_days_in_month=30,
            paid_days=Decimal("30.0"),
            gross_earnings=Decimal("80000.00"),
            total_deductions=Decimal("8000.00"),
            net_pay=Decimal("72000.00"),
        ),
        Payslip(
            id=uuid.uuid4(),
            company_id=cid_b,
            payroll_run_id=run_b.id,
            employee_id=emp_b.id,
            payslip_number=f"PAY-B1-{uuid.uuid4().hex[:6]}",
            period_month=today.month,
            period_year=today.year,
            total_days_in_month=30,
            paid_days=Decimal("30.0"),
            gross_earnings=Decimal("999000.00"),
            total_deductions=Decimal("99000.00"),
            net_pay=Decimal("900000.00"),
        ),
        EmployeeRiskAssessment(
            id=uuid.uuid4(),
            company_id=cid_a,
            employee_id=emp_peer.id,
            flight_risk_score=84,
            resignation_risk_score=82,
            overall_risk_level="HIGH",
        ),
        EmployeeRiskAssessment(
            id=uuid.uuid4(),
            company_id=cid_b,
            employee_id=emp_b.id,
            flight_risk_score=91,
            resignation_risk_score=90,
            overall_risk_level="HIGH",
        ),
        ComplianceObligation(
            id=uuid.uuid4(),
            company_id=cid_a,
            obligation_type="PF",
            period_label="Current",
            due_date=today - timedelta(days=2),
            status="OVERDUE",
        ),
        EmployeeWellnessLog(
            id=uuid.uuid4(),
            employee_id=emp_sub.id,
            mood_score=8,
            stress_level="LOW",
            sleep_hours=Decimal("7.5"),
            burnout_detected=False,
            logged_at=today,
        ),
    ])

    job_a = Job(
        id=uuid.uuid4(),
        company_id=cid_a,
        title="Backend Engineer",
        slug=f"backend-eng-{uuid.uuid4().hex[:6]}",
        department="Engineering",
        designation="Senior SWE",
        location="Remote",
        job_description="FastAPI + Postgres",
        status="PUBLISHED",
        vacancies=2,
    )
    session.add(job_a)
    await session.flush()
    session.add(JobSkill(id=uuid.uuid4(), job_id=job_a.id, skill_name="PostgreSQL"))
    session.add(EmployeeSkill(id=uuid.uuid4(), employee_id=emp_sub.id, skill_name="PostgreSQL", proficiency="INTERMEDIATE"))
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        # 1. Unauthenticated -> 401
        r_unauth = await client.get("/api/v1/ai/analytics/dashboard")
        assert r_unauth.status_code == 401

        # 2. Forbidden roles -> 403 (and tampered JWT role claim -> 401/403)
        for role_label, hdrs in (
            ("employee", _auth_headers(emp_u)),
            ("it_admin", _auth_headers(it_u)),
            ("intern", _auth_headers(intern_u)),
        ):
            for path in (
                "/api/v1/ai/analytics/dashboard",
                "/api/v1/ai/analytics/payroll-trend",
                "/api/v1/ai-hub/analytics-center",
                "/api/v1/ai-hub/analytics-center/diversity",
            ):
                r_forb = await client.get(path, headers=hdrs)
                assert r_forb.status_code == 403, f"Expected 403 for {role_label} on {path}, got {r_forb.status_code}"

        r_tampered = await client.get("/api/v1/ai/analytics/dashboard", headers=_auth_headers(emp_u, role_override="recruiter"))
        assert r_tampered.status_code in (401, 403)

        # 3. Cross-tenant ?company_id rejection -> 403
        r_cross = await client.get(f"/api/v1/ai/analytics/dashboard?company_id={cid_b}", headers=_auth_headers(hr_a))
        assert r_cross.status_code == 403

        # 4. Authorized HR Admin & Executive full tenant access + strict tenant isolation
        for auth_user in (hr_a, exec_a):
            r_ok = await client.get("/api/v1/ai/analytics/dashboard", headers=_auth_headers(auth_user))
            assert r_ok.status_code == 200, r_ok.text
            assert "Secret BetaPerson" not in r_ok.text
            assert "999000" not in r_ok.text
            dash_a = AnalyticsDashboardData.model_validate(r_ok.json()["data"])
            k_a = {k["key"]: k for k in dash_a.kpis}
            assert k_a["active_employees"]["value"] == 3
            assert dash_a.payrollTrend[-1].payroll_cost == 150000.0

        # 5. Diversity endpoint works cleanly without decrypting encrypted PII and reflects real gender breakdown
        r_div = await client.get("/api/v1/ai-hub/analytics-center/diversity", headers=_auth_headers(hr_a))
        assert r_div.status_code == 200, r_div.text
        div = DiversityAnalysisResponse.model_validate(r_div.json()["data"])
        assert div.totalEmployees == 3
        genders = {g.category: g.count for g in div.genderDiversity}
        assert genders == {"Male": 2, "Female": 1}

        # 6. Attrition endpoint matches AttritionRiskItem.flight_risk_score cleanly (no AttributeError)
        r_att = await client.get("/api/v1/ai-hub/analytics-center/attrition", headers=_auth_headers(hr_a))
        assert r_att.status_code == 200, r_att.text
        att = AttritionAnalysisResponse.model_validate(r_att.json()["data"])
        assert att.highRiskCount == 1
        assert [p.employeeId for p in att.topRiskProfiles] == [str(emp_peer.id)]

        # 7. Manager RBAC: hierarchy-scoped + forbidden from payroll endpoints + payroll redacted from dashboard
        r_mgr_pay = await client.get("/api/v1/ai/analytics/payroll-trend", headers=_auth_headers(mgr_a))
        assert r_mgr_pay.status_code == 403

        r_mgr_dash = await client.get("/api/v1/ai/analytics/dashboard", headers=_auth_headers(mgr_a))
        assert r_mgr_dash.status_code == 200, r_mgr_dash.text
        mgr_dash = AnalyticsDashboardData.model_validate(r_mgr_dash.json()["data"])
        k_mgr = {k["key"]: k for k in mgr_dash.kpis}
        # Manager sees only their hierarchy subtree (1 or 2 <= 2), NEVER peer outside subtree
        assert 1 <= int(k_mgr["active_employees"]["value"]) < 3
        assert mgr_dash.payrollTrend == []
        assert k_mgr["payroll_health"]["value"] is None
        assert k_mgr["payroll_health"]["available"] is False
        assert "150,000" not in (mgr_dash.summary.executiveSummary or "")
        assert "Karan Peer" not in r_mgr_dash.text

        # 8. Super Admin targeting specific company
        r_sa_b = await client.get(f"/api/v1/ai/analytics/dashboard?company_id={cid_b}", headers=_auth_headers(super_admin))
        assert r_sa_b.status_code == 200, r_sa_b.text
        dash_b = AnalyticsDashboardData.model_validate(r_sa_b.json()["data"])
        k_b = {k["key"]: k for k in dash_b.kpis}
        assert k_b["active_employees"]["value"] == 1
        assert dash_b.payrollTrend[-1].payroll_cost == 999000.0
        assert "Karan Peer" not in r_sa_b.text

        # 9. HR Beta sees only Beta data
        r_b = await client.get("/api/v1/ai/analytics/dashboard", headers=_auth_headers(hr_b))
        assert r_b.status_code == 200, r_b.text
        assert "Karan Peer" not in r_b.text
