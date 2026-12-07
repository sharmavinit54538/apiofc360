from datetime import date
from decimal import Decimal
import pytest
from sqlalchemy import select
from app.core.exceptions import ConflictException
from app.models.audit_log import AuditLog
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.leave_balance import LeaveBalance
from app.services.payroll.leave_reconciliation_service import LeaveReconciliationService as Service
from test_financial_registry_postgres import registry_session
from test_fnf_remaining_posting_postgres import seed
from payroll_migrated_db import seed_payroll_actor


@pytest.mark.asyncio
async def test_dry_run_and_explicit_correction(registry_session):
    db=registry_session;args,ids=await seed(db)
    balance=await db.get(LeaveBalance,ids[0]);cid=balance.company_id;emp=balance.employee_id
    balance.year=date.today().year;balance.allocated_days=Decimal('20');balance.used_days=Decimal('2')
    balance.encashed_days=Decimal('0');balance.carried_forward_days=Decimal('0');balance.balance_days=Decimal('17')
    db.add(EmployeeLeavePolicy(employee_id=emp,leave_type=balance.leave_type,total_days=Decimal('20'),used_days=Decimal('2')))
    await db.commit()
    actor=await seed_payroll_actor(db,cid)
    options=dict(company_id=cid,as_of=date.today(),year=balance.year,employee_id=emp)
    report=(await Service.report(db,**options))[0]
    assert report['status']=='MISMATCH' and report['can_correct'] and report['delta']=='1.00'
    assert (await db.get(LeaveBalance,ids[0],populate_existing=True)).balance_days==Decimal('17')
    await Service.apply_correction(db,company_id=cid,actor_id=actor,expected=report,reason='Verified source snapshot')
    await db.commit()
    assert (await Service.report(db,**options))[0]['status']=='MATCH'
    assert (await db.get(LeaveBalance,ids[0],populate_existing=True)).balance_days==Decimal('18')
    assert await db.scalar(select(AuditLog.id).where(AuditLog.company_id==cid,AuditLog.action=='LEAVE_LEDGER_CORRECTED'))
    with pytest.raises(ConflictException):
        await Service.apply_correction(db,company_id=cid,actor_id=actor,expected=report,reason='Stale duplicate')
