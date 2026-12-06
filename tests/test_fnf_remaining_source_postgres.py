"""Actual provisional FnF source evidence with synthetic PostgreSQL data.
No authorization, finalization, or external payment is performed.
"""
from datetime import datetime, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import select

from app.models.leave_balance import LeaveBalance
from app.models.payroll import AdvanceLoan, AdvanceLoanInstallment, BonusAward, ReimbursementClaim
from app.models.payroll_models import VariableInput
from app.services.fnf_calculation_service import FnfCalculationService
from test_financial_registry_postgres import registry_session
from test_payroll_lock_arrears_ot_parallel import _seed_net_edge_run


async def preview(db, emp, period):
    return await FnfCalculationService(db).calculate_settlement_for_employee(
        employee_id=emp.id, last_working_date=period.end_date)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['bonus', 'reimbursement'])
async def test_ambiguous_direct_and_variable_sources_withheld(registry_session, kind):
    db = registry_session
    company, emp, period, run = await _seed_net_edge_run(db, gross_paise=4800000)
    common = dict(id=uuid.uuid4(), company_id=company.id, employee_id=emp.id,
                  amount=Decimal('1000.00'), status='APPROVED', approved_by=run.created_by,
                  approved_at=datetime.now(timezone.utc))
    direct = (BonusAward(**common) if kind == 'bonus' else ReimbursementClaim(
        **common, category='TRAVEL', claim_date=period.start_date, currency='INR'))
    db.add(direct)
    await db.commit()
    key = 'bonus_paise' if kind == 'bonus' else 'reimbursements_paise'
    before = await preview(db, emp, period)
    assert before[key] == 100000
    assert before['calculation_is_provisional'] is True
    variable = VariableInput(id=uuid.uuid4(), company_id=company.id, employee_id=emp.id,
        period_id=period.id, type=kind, amount_paise=100000, status='APPROVED',
        is_locked=False, description='Synthetic ambiguous alias')
    db.add(variable)
    await db.commit()
    after = await preview(db, emp, period)
    assert after[key] == 0
    held = {x['id']: x for x in after['withheld_financial_sources']}
    assert held[str(direct.id)]['amount_paise'] == 100000
    assert held[str(variable.id)]['reason'] == 'DERIVED_SOURCE_PROVENANCE_REQUIRED'
    assert not held[str(direct.id)]['payment_verified']
    assert after['calculation_is_provisional'] is True
    await db.refresh(direct)
    await db.refresh(variable)
    assert direct.status == 'APPROVED' and not variable.is_locked


@pytest.mark.asyncio
async def test_claim_with_payment_evidence_not_added_to_fnf(registry_session):
    db = registry_session
    company, emp, period, run = await _seed_net_edge_run(db, gross_paise=4800000)
    row = ReimbursementClaim(id=uuid.uuid4(), company_id=company.id, employee_id=emp.id,
        category='TRAVEL', claim_date=period.start_date, amount=Decimal('123.45'), currency='INR',
        status='APPROVED', approved_by=run.created_by, approved_at=datetime.now(timezone.utc),
        payment_reference='SYNTHETIC-REF')
    db.add(row)
    await db.commit()
    result = await preview(db, emp, period)
    assert result['reimbursements_paise'] == 0
    assert any(x['id'] == str(row.id) and x['reason'] == 'CLAIM_PAYMENT_EVIDENCE_REQUIRES_REVIEW'
               for x in result['withheld_financial_sources'])


@pytest.mark.asyncio
async def test_leave_evidence_exact_and_read_only(registry_session):
    db = registry_session
    company, emp, period, _ = await _seed_net_edge_run(db, gross_paise=4800000)
    row = LeaveBalance(id=uuid.uuid4(), company_id=company.id, employee_id=emp.id,
        leave_type='EL', year=period.end_date.year, allocated_days=Decimal('20'),
        used_days=Decimal('4.25'), carried_forward_days=Decimal('0'), balance_days=Decimal('7.50'),
        encashable=True, encashable_days=Decimal('5.25'), encashment_base='BASIC', encashment_divisor=30)
    db.add(row)
    await db.commit()
    result = await preview(db, emp, period)
    item = next(x for x in result['financial_sources'] if x['id'] == str(row.id))
    assert Decimal(item['evidence']['candidate_days']) == Decimal('5.25')
    assert result['leave_encashment_paise'] == 840000
    assert result['calculation_is_provisional'] is True
    await db.refresh(row)
    assert row.balance_days == Decimal('7.50') and row.used_days == Decimal('4.25')


@pytest.mark.asyncio
async def test_loan_history_mismatch_withheld_then_evidence_reconciles(registry_session):
    db = registry_session
    company, emp, period, run = await _seed_net_edge_run(db, gross_paise=4800000)
    loan = AdvanceLoan(id=uuid.uuid4(), company_id=company.id, employee_id=emp.id,
        loan_type='LOAN', principal_amount=Decimal('1000'), outstanding_balance=Decimal('750'),
        emi_amount=Decimal('250'), total_installments=4, installments_paid=1,
        start_from_month=8, start_from_year=2026, status='ACTIVE', approved_by=run.created_by)
    db.add(loan)
    await db.commit()
    before = await preview(db, emp, period)
    assert before['loan_recovery_paise'] == 0
    assert any(x['id'] == str(loan.id) and x['reason'] == 'LOAN_HISTORY_REQUIRES_RECONCILIATION'
               for x in before['withheld_financial_sources'])
    db.add(AdvanceLoanInstallment(id=uuid.uuid4(), loan_id=loan.id, period_month=8, period_year=2026,
        emi_amount=Decimal('250'), balance_after=Decimal('750'), status='DEDUCTED'))
    await db.commit()
    after = await preview(db, emp, period)
    assert after['loan_recovery_paise'] == 75000
    item = next(x for x in after['financial_sources'] if x['id'] == str(loan.id))
    assert item['evidence']['deducted_paise'] == 25000
    assert item['evidence']['payment_verified'] is False
    await db.refresh(loan)
    assert loan.outstanding_balance == Decimal('750') and loan.installments_paid == 1
