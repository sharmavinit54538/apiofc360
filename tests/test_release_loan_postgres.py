from decimal import Decimal
from datetime import date
import uuid
import pytest
from sqlalchemy import select
from app.models.company import Company
from app.models.payroll import AdvanceLoan, AdvanceLoanInstallment, PayrollAuditLog
from app.api.payroll.services.advance_service import AdvanceService
from app.services.payroll.run_service import PayrollRunService
from test_financial_registry_postgres import registry_session
from test_payroll_lock_arrears_ot_parallel import _seed_net_edge_run
from payroll_migrated_db import seed_payroll_actor

@pytest.mark.asyncio
async def test_actual_last_emi_clears_exact_balance(registry_session):
    db=registry_session
    company,emp,period,run=await _seed_net_edge_run(db,gross_paise=100000,loan_emi_paise=10000)
    loan=await db.scalar(select(AdvanceLoan).where(AdvanceLoan.employee_id==emp.id))
    loan.outstanding_balance=Decimal('33.34');loan.emi_amount=Decimal('33.33');loan.installments_paid=2
    loan_id=loan.id
    for month in (7,8):
        db.add(AdvanceLoanInstallment(id=uuid.uuid4(),loan_id=loan.id,period_month=month,period_year=2026,
            emi_amount=Decimal('33.33'),balance_after=Decimal('66.67' if month==7 else '33.34'),status='DEDUCTED'))
    await db.commit()
    await PayrollRunService.execute_run_calculation(db,run.id,company_id=company.id)
    await db.refresh(loan)
    assert loan.outstanding_balance==0 and loan.installments_paid==3 and loan.status=='CLOSED'
    inst=await db.scalar(select(AdvanceLoanInstallment).where(AdvanceLoanInstallment.loan_id==loan_id,
        AdvanceLoanInstallment.period_month==period.period_month,AdvanceLoanInstallment.period_year==period.period_year))
    assert inst.emi_amount==Decimal('33.34') and inst.balance_after==0

@pytest.mark.asyncio
async def test_legacy_loan_list_and_approval_tenant_scope(registry_session):
    db=registry_session
    company,emp,period,run=await _seed_net_edge_run(db,gross_paise=100000,loan_emi_paise=10000)
    other=Company(id=uuid.uuid4(),name='Synthetic other loan tenant');db.add(other);await db.commit()
    actor=await seed_payroll_actor(db,company.id)
    loan=await db.scalar(select(AdvanceLoan).where(AdvanceLoan.employee_id==emp.id))
    loan.company_id=other.id;loan.status='PENDING_MANAGER';await db.commit()
    service=AdvanceService(db,company_id=company.id,actor_id=actor)
    assert await service.list_loans()==[]
    with pytest.raises(ValueError,match='not found'): await service.approve_loan(str(loan.id))
    with pytest.raises(ValueError): await AdvanceService(db).list_loans()
    loan.company_id=company.id;await db.commit()
    result=await service.approve_loan(str(loan.id))
    assert result['status']=='APPROVED'
    log=await db.scalar(select(PayrollAuditLog).where(PayrollAuditLog.entity_id==loan.id,
        PayrollAuditLog.action=='APPROVE_ADVANCE_LOAN'))
    assert log.company_id==company.id and log.actor_id==actor
    assert (await service.list_loans())[0]['paymentStatus']=='UNVERIFIED'
