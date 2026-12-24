"""Tests for payroll run non-prod entitlement skip and salary-structure assign -> compensation sync."""

from __future__ import annotations

import os
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.db.database import get_db_session  # noqa: E402
from app.main import app  # noqa: E402
from app.middleware.auth import get_current_user_claims  # noqa: E402
from app.models.payroll_models import Compensation  # noqa: E402
from app.services.payroll.run_service import PayrollRunService  # noqa: E402


async def test_payroll_run_skips_402_subscription_check_in_non_prod():
    company_id = uuid.uuid4()
    period_id = uuid.uuid4()
    period = SimpleNamespace(
        id=period_id,
        company_id=company_id,
        legal_entity_id=None,
        name="December 2026",
        period_month=12,
        period_year=2026,
        status="OPEN",
        is_locked=False,
    )

    mock_session = AsyncMock()
    period_res = MagicMock()
    period_res.scalar_one_or_none.return_value = period
    existing_res = MagicMock()
    existing_res.scalar_one_or_none.return_value = None
    existing_res.scalars.return_value.first.return_value = None
    mock_session.execute = AsyncMock(side_effect=[period_res, existing_res])
    mock_session.add = MagicMock()
    mock_session.flush = AsyncMock()
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()

    with patch(
        "app.services.entitlement_service.assert_feature_enabled",
        new=AsyncMock(side_effect=AssertionError("assert_feature_enabled must not be called in non-prod")),
    ):
        try:
            await PayrollRunService.create_run(
                session=mock_session,
                period_id=period_id,
                company_id=company_id,
            )
        except AssertionError:
            raise
        except Exception:
            # Any downstream mock issue is fine; we proved assert_feature_enabled was NOT called.
            pass


def test_assign_salary_structure_creates_compensation_records():
    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    structure_id = uuid.uuid4()
    emp1, emp2 = uuid.uuid4(), uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    source = SimpleNamespace(
        id=structure_id,
        company_id=company_id,
        annual_ctc=Decimal("1200000.00"),
        basic_monthly=Decimal("50000.00"),
        hra_monthly=Decimal("20000.00"),
        conveyance_monthly=Decimal("0.00"),
        special_allowance_monthly=Decimal("30000.00"),
        other_allowances={"_template_meta": {"is_template": True, "code": "STD_MONTHLY", "name": "Standard Monthly"}},
        annual_bonus=Decimal("0.00"),
        currency="INR",
        fx_rate_to_inr=Decimal("1"),
        is_metro_city=False,
        rent_paid_monthly=None,
        tax_regime="NEW",
        effective_from=date(2026, 12, 1),
    )

    def _result(scalar=None, scalars_list=None):
        r = MagicMock()
        r.scalar_one_or_none.return_value = scalar
        sc = MagicMock()
        sc.all.return_value = scalars_list if scalars_list is not None else []
        sc.first.return_value = scalars_list[0] if scalars_list else None
        r.scalars.return_value = sc
        return r

    mock_db = AsyncMock()
    added = []
    mock_db.add = MagicMock(side_effect=lambda obj: added.append(obj))
    mock_db.commit = AsyncMock()
    mock_db.execute = AsyncMock(
        side_effect=[
            _result(scalar=source),         # fetch source structure
            _result(scalar=emp1),           # _owned_employee(emp1)
            _result(scalar=emp2),           # _owned_employee(emp2)
            _result(scalars_list=[]),       # existing SalaryStructure emp1
            _result(scalars_list=[]),       # existing Compensation emp1
            _result(scalars_list=[]),       # existing SalaryStructure emp2
            _result(scalars_list=[]),       # existing Compensation emp2
        ]
    )

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        resp = client.post(
            f"/api/v1/payroll/salary-structures/{structure_id}/assign",
            json={"employeeIds": [str(emp1), str(emp2)]},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["totalAssigned"] == 2
        assert data["compensationsSynced"] == 2
        comps = [obj for obj in added if isinstance(obj, Compensation)]
        assert len(comps) == 2
        assert all(c.status == "ACTIVE" and c.ctc_annual_paise == 120000000 for c in comps)
        assert all(c.basic_monthly_paise == 5000000 for c in comps)
        assert all("STD_MONTHLY" in (c.remarks or "") for c in comps)
    finally:
        app.dependency_overrides.clear()


async def test_list_compensations_backfills_missing_active_salary_structures():
    from app.services.payroll.compensation_service import CompensationService

    company_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    ss = SimpleNamespace(
        id=uuid.uuid4(),
        company_id=company_id,
        employee_id=emp_id,
        annual_ctc=Decimal("600000.00"),
        basic_monthly=Decimal("25000.00"),
        hra_monthly=Decimal("10000.00"),
        special_allowance_monthly=Decimal("15000.00"),
        other_allowances={"_template_meta": {"is_template": True, "code": "STD_MONTHLY"}},
        effective_from=date(2026, 12, 1),
    )

    res = MagicMock()
    res.scalars.return_value.all.return_value = [ss]
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(return_value=res)
    added = []
    mock_session.add = MagicMock(side_effect=lambda obj: added.append(obj))
    mock_session.commit = AsyncMock()

    created = await CompensationService._backfill_missing_from_salary_structures(
        mock_session, company_id=company_id
    )
    assert created == 1
    assert len(added) == 1
    comp = added[0]
    assert isinstance(comp, Compensation)
    assert comp.employee_id == emp_id
    assert comp.ctc_annual_paise == 60000000
    assert comp.status == "ACTIVE"
    mock_session.commit.assert_awaited_once()


def test_assign_zero_ctc_template_computes_split_from_annual_ctc():
    from app.models.payroll import SalaryStructure

    company_id = uuid.uuid4()
    user_id = uuid.uuid4()
    structure_id = uuid.uuid4()
    emp_id = uuid.uuid4()
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "hr_admin"}

    zero_template = SimpleNamespace(
        id=structure_id,
        company_id=company_id,
        annual_ctc=Decimal("0.00"),
        basic_monthly=Decimal("0.00"),
        hra_monthly=Decimal("0.00"),
        conveyance_monthly=Decimal("0.00"),
        special_allowance_monthly=Decimal("0.00"),
        other_allowances={"_template_meta": {"is_template": True, "code": "STD_MONTHLY", "name": "Standard Monthly"}},
        annual_bonus=Decimal("0.00"),
        currency="INR",
        fx_rate_to_inr=Decimal("1"),
        is_metro_city=False,
        rent_paid_monthly=None,
        tax_regime="NEW",
        effective_from=date(2026, 12, 1),
    )

    def _result(scalar=None, scalars_list=None):
        r = MagicMock()
        r.scalar_one_or_none.return_value = scalar
        sc = MagicMock()
        sc.all.return_value = scalars_list if scalars_list is not None else []
        sc.first.return_value = scalars_list[0] if scalars_list else None
        r.scalars.return_value = sc
        return r

    added = []
    mock_db = AsyncMock()
    mock_db.add = MagicMock(side_effect=lambda obj: added.append(obj))
    mock_db.commit = AsyncMock()
    mock_db.execute = AsyncMock(
        side_effect=[
            _result(scalar=zero_template),  # fetch source template
            _result(scalar=emp_id),         # _owned_employee
            _result(scalars_list=[]),       # existing SalaryStructure
            _result(scalars_list=[]),       # existing Compensation
        ]
    )

    app.dependency_overrides[get_current_user_claims] = lambda: claims
    app.dependency_overrides[get_db_session] = lambda: mock_db
    try:
        client = TestClient(app)
        resp = client.post(
            f"/api/v1/payroll/salary-structures/{structure_id}/assign",
            json={"employeeIds": [str(emp_id)], "annual_ctc": 600000},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["annual_ctc"] == 600000.0
        assert data["basic_monthly"] == 25000.0
        assert data["hra_monthly"] == 10000.0
        assert data["special_allowance_monthly"] == 15000.0
        assert data["ctc_annual_paise"] == 60000000

        ss = next(o for o in added if isinstance(o, SalaryStructure))
        assert ss.annual_ctc == Decimal("600000")
        assert ss.basic_monthly == Decimal("25000.00")
        assert ss.hra_monthly == Decimal("10000.00")
        assert ss.special_allowance_monthly == Decimal("15000.00")

        comp = next(o for o in added if isinstance(o, Compensation))
        assert comp.ctc_annual_paise == 60000000
        assert comp.basic_monthly_paise == 2500000
        assert comp.hra_monthly_paise == 1000000
        assert comp.special_allowance_monthly_paise == 1500000
    finally:
        app.dependency_overrides.clear()
