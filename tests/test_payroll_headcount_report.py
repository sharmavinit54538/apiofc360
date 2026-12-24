"""Tests for Headcount Report reconciliation on PayrollReportService (headcount_report)."""

from __future__ import annotations

import os
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/testdb")

from app.services.payroll.report_service import PayrollReportService  # noqa: E402


def _emp(dept: str, status: str, is_active: bool, joining_date: date, exit_date: date | None = None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        department=dept,
        status=status,
        employment_status=status,
        is_active=is_active,
        joining_date=joining_date,
        last_working_date=exit_date,
        created_at=None,
    )


async def test_headcount_report_reconciles_opening_joiners_exits_closing():
    company_id = uuid.uuid4()
    emps = [
        _emp("Engineering", "ACTIVE", True, date(2025, 3, 1)),
        _emp("Engineering", "ACTIVE", True, date(2026, 12, 10)),  # joiner in Dec 2026
        _emp("Human Resources", "ACTIVE", True, date(2024, 6, 1)),
        _emp("Sales & Marketing", "EXITED", False, date(2024, 1, 1), exit_date=date(2026, 12, 15)),  # exit in Dec 2026
        _emp("IT", "ACTIVE", True, date(2025, 9, 1)),
        _emp("Executive", "INVITED", False, date(2026, 12, 20)),  # invited, excluded from headcount reconciliation
    ]

    res = MagicMock()
    res.scalars.return_value.all.return_value = emps
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(return_value=res)

    out = await PayrollReportService.get_report_data(
        session=mock_session,
        report_key="headcount_report",
        filters={"start_date": "2026-12-01", "end_date": "2026-12-31"},
        company_id=company_id,
    )

    totals = out["totals"]
    assert totals["opening_headcount"] == 4
    assert totals["joiners"] == 1
    assert totals["exits"] == 1
    assert totals["closing_headcount"] == 4
    assert totals["opening_headcount"] + totals["joiners"] - totals["exits"] == totals["closing_headcount"]
    assert totals["is_balanced"] is True
    assert totals["active_headcount"] == 4
    assert totals["invited"] == 1
    assert totals["exited"] == 1

    # Top-level mirrors totals
    assert out["opening_headcount"] == totals["opening_headcount"]
    assert out["joiners"] == totals["joiners"]
    assert out["exits"] == totals["exits"]
    assert out["closing_headcount"] == totals["closing_headcount"]

    # Every department row balances cleanly
    by_dept = {r["department"]: r for r in out["data"]}
    for r in by_dept.values():
        assert r["opening_headcount"] + r["joiners"] - r["exits"] == r["closing_headcount"]
    assert by_dept["Engineering"]["opening_headcount"] == 1
    assert by_dept["Engineering"]["joiners"] == 1
    assert by_dept["Engineering"]["closing_headcount"] == 2
    assert by_dept["Sales & Marketing"]["opening_headcount"] == 1
    assert by_dept["Sales & Marketing"]["exits"] == 1
    assert by_dept["Sales & Marketing"]["closing_headcount"] == 0
