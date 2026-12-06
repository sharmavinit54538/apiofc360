"""Focused, database-free checks for the phase-one FnF workflow review."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from fastapi import HTTPException
from app.services.payroll.full_and_final_service import FullAndFinalService


def snapshot():
    employee_id, company_id, exit_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    day = date(2026, 9, 30)
    keys = ("pending_salary_paise", "prorated_salary_paise", "arrears_paise",
            "leave_encashment_paise", "gratuity_paise", "bonus_paise", "incentives_paise",
            "reimbursements_paise", "notice_payout_paise", "notice_recovery_paise",
            "total_loan_recovery_paise", "asset_recovery_paise", "statutory_pf_paise",
            "statutory_esi_paise", "professional_tax_paise", "tds_paise", "other_deductions_paise")
    breakup = dict.fromkeys(keys, 0)
    breakup.update(bonus_paise=10000, gross_earnings_paise=10000, total_deductions_paise=0,
                   net_payable_paise=10000, source_manifest_version=1,
                   employee_id=str(employee_id), exit_id=str(exit_id), last_working_date=day.isoformat(),
                   financial_sources=[], withheld_financial_sources=[], finalization_blockers=[],
                   calculation_is_provisional=False)
    return SimpleNamespace(employee_id=employee_id, company_id=company_id, exit_id=exit_id,
                           last_working_date=day, resignation_date=date(2026, 8, 31),
                           notice_period_days_required=30, notice_period_days_served=30,
                           gross_earnings_paise=10000, total_deductions_paise=0, net_payable_paise=10000,
                           settlement_breakup=breakup)


@pytest.mark.parametrize("field,value", [
    ("withheld_financial_sources", [{"reason": "ALREADY_POSTED"}]),
    ("financial_sources", [{"type": "variable_input"}]),
    ("finalization_blockers", ["STATUTORY_CONFIGURATION_REQUIRES_VALIDATION"]),
    ("calculation_is_provisional", True),
])
def test_unreconciled_preview_never_authorizes_payment(field, value):
    s = snapshot()
    s.settlement_breakup[field] = value
    with pytest.raises(HTTPException) as exc:
        FullAndFinalService._require_reconciled_breakup(s)
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "FNF_RECONCILIATION_REQUIRED"


@pytest.mark.parametrize("field", ["withheld_financial_sources", "financial_sources", "finalization_blockers", "calculation_is_provisional"])
def test_incomplete_manifest_rejected(field):
    s = snapshot()
    del s.settlement_breakup[field]
    with pytest.raises(HTTPException) as exc:
        FullAndFinalService._require_reconciled_breakup(s)
    assert exc.value.status_code == 409


@pytest.mark.parametrize("field,value", [
    ("employee_id", str(uuid.uuid4())), ("exit_id", str(uuid.uuid4())),
    ("last_working_date", "2026-10-01"), ("net_payable_paise", 9999),
    ("source_manifest_version", True), ("bonus_paise", True),
])
def test_invalid_snapshot_rejected(field, value):
    s = snapshot()
    s.settlement_breakup[field] = value
    with pytest.raises(HTTPException) as exc:
        FullAndFinalService._require_reconciled_breakup(s)
    assert exc.value.status_code == 409


@pytest.mark.parametrize("actor", [None, uuid.UUID(int=0), "not-a-uuid"])
def test_invalid_actor_rejected(actor):
    with pytest.raises(HTTPException) as exc:
        FullAndFinalService._require_actor(actor)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_changed_snapshot_rejected_before_approval(monkeypatch):
    s = snapshot()
    fresh = dict(s.settlement_breakup, calculation_is_provisional=True,
                 finalization_blockers=["FINANCIAL_SOURCE_ALREADY_OWNED"])
    compute = AsyncMock(return_value=fresh)
    monkeypatch.setattr(FullAndFinalService, "_compute_real_breakup", compute)
    with pytest.raises(HTTPException) as exc:
        await FullAndFinalService._assert_current_snapshot(object(), s)
    assert exc.value.status_code == 409
    assert compute.call_args.kwargs["company_id"] == s.company_id


@pytest.mark.asyncio
async def test_unchanged_provisional_preview_can_be_reviewed_but_not_paid(monkeypatch):
    s = snapshot()
    s.settlement_breakup.update(calculation_is_provisional=True,
                               finalization_blockers=["FNF_RECONCILIATION_REQUIRED"])
    monkeypatch.setattr(FullAndFinalService, "_compute_real_breakup", AsyncMock(return_value=dict(s.settlement_breakup)))
    await FullAndFinalService._assert_current_snapshot(object(), s)
    with pytest.raises(HTTPException) as exc:
        FullAndFinalService._require_reconciled_breakup(s)
    assert exc.value.status_code == 409
