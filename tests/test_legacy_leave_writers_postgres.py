"""Synthetic migrated PostgreSQL only; never call production or real bank APIs."""
from datetime import date
from decimal import Decimal
import pytest
from sqlalchemy import select
from app.core.exceptions import ConflictException
from app.models.data_migration import DataMigrationBatch
from app.models.employee import Employee
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.leave_balance import LeaveBalance
from app.models.settings_models import LeaveSettings
from app.services.data_migration_service import DataMigrationService
from app.services.leave_settings_service import run_monthly_leave_accrual, run_annual_carry_forward, run_leave_encashment
from app.services.payroll.fnf_remaining_posting_service import FnfRemainingPostingService
from test_financial_registry_postgres import registry_session
from test_fnf_remaining_posting_postgres import seed, finish

async def import_batch(db, cid, emp_id, year):
    batch = await DataMigrationService(db).validate_payload(company_id=cid,migration_type="LEAVE_BALANCES",rows=[{
        "employee_uuid":str(emp_id),"leave_type":"EL","year":year,"allocated_days":"20","used_days":"2","balance_days":"18","encashable":True,"encashable_days":"5"}])
    assert batch.status == "VALIDATED", batch.validation_errors_json
    return batch.id

@pytest.mark.asyncio
async def test_owned_import_preserves_posted_balance(registry_session):
    db=registry_session;args,ids=await seed(db)
    async with FnfRemainingPostingService.posting_transaction(db,**args) as owner: finish(owner,args["actor_id"])
    await db.commit()
    leave=await db.get(LeaveBalance,ids[0]); cid=leave.company_id
    batch_id=await import_batch(db,cid,leave.employee_id,leave.year)
    with pytest.raises(ConflictException): await DataMigrationService(db).commit_batch(batch_id,company_id=cid)
    current=await db.get(LeaveBalance,ids[0],populate_existing=True)
    assert current.balance_days == Decimal("2.25") and current.encashed_days == Decimal("5.25")
    assert (await db.get(DataMigrationBatch,batch_id,populate_existing=True)).status == "VALIDATED"

@pytest.mark.asyncio
@pytest.mark.parametrize("stale",[False,True])
async def test_import_and_exact_rollback(registry_session,stale):
    db=registry_session;args,ids=await seed(db)
    leave=await db.get(LeaveBalance,ids[0]);cid=leave.company_id
    batch_id=await import_batch(db,cid,leave.employee_id,leave.year)
    service=DataMigrationService(db)
    assert (await service.commit_batch(batch_id,company_id=cid)).status=="COMMITTED"
    leave=await db.get(LeaveBalance,ids[0],populate_existing=True)
    assert leave.balance_days == Decimal("18") and leave.used_days == Decimal("2")
    if stale:
        leave.balance_days=Decimal("17");await db.commit()
        with pytest.raises(ConflictException): await service.rollback_batch(batch_id,company_id=cid)
        assert (await db.get(LeaveBalance,ids[0],populate_existing=True)).balance_days==Decimal("17")
    else:
        assert (await service.rollback_batch(batch_id,company_id=cid)).status=="ROLLED_BACK"
        leave=await db.get(LeaveBalance,ids[0],populate_existing=True)
        assert leave.balance_days==Decimal("7.50") and leave.used_days==Decimal("4.25")

@pytest.mark.asyncio
async def test_null_year_import_reuses_and_restores_row(registry_session):
    db=registry_session;args,ids=await seed(db)
    leave=await db.get(LeaveBalance,ids[0]);cid=leave.company_id;emp=leave.employee_id
    leave.year=None;await db.commit()
    batch_id=await import_batch(db,cid,emp,None)
    service=DataMigrationService(db);await service.commit_batch(batch_id,company_id=cid)
    rows=(await db.scalars(select(LeaveBalance).where(LeaveBalance.employee_id==emp,LeaveBalance.year.is_(None)))).all()
    assert len(rows)==1 and rows[0].id==ids[0] and rows[0].balance_days==18
    await service.rollback_batch(batch_id,company_id=cid)
    assert (await db.get(LeaveBalance,ids[0],populate_existing=True)).balance_days==Decimal("7.50")

@pytest.mark.asyncio
async def test_scheduled_jobs_respect_owned_leave(registry_session):
    db=registry_session;args,ids=await seed(db)
    async with FnfRemainingPostingService.posting_transaction(db,**args) as owner: finish(owner,args["actor_id"])
    await db.commit()
    leave=await db.get(LeaveBalance,ids[0]);cid=leave.company_id;emp_id=leave.employee_id
    employee=await db.get(Employee,emp_id);employee.status="ACTIVE"
    db.add(EmployeeLeavePolicy(employee_id=emp_id,leave_type="EL",total_days=Decimal("24"),used_days=Decimal("0"),effective_from=date(2020,1,1)))
    await db.commit()
    for job in (run_monthly_leave_accrual,run_annual_carry_forward):
        result=await job(db,company_id=cid)
        assert any(e["employee_id"]==str(emp_id) for e in result["errors"]),result
    result=await run_leave_encashment(db)
    assert result["encashed"]==0 and result["errors"][0]["code"]=="LEAVE_ENCASHMENT_POSTING_REQUIRED"
    current=await db.get(LeaveBalance,ids[0],populate_existing=True)
    assert current.balance_days==Decimal("2.25") and current.encashed_days==Decimal("5.25")

@pytest.mark.asyncio
async def test_unowned_accrual_updates_authoritative_balance(registry_session):
    db=registry_session;args,ids=await seed(db)
    leave=await db.get(LeaveBalance,ids[0]);cid=leave.company_id;emp_id=leave.employee_id
    leave.year=date.today().year
    employee=await db.get(Employee,emp_id);employee.status="ACTIVE"
    db.add(EmployeeLeavePolicy(employee_id=emp_id,leave_type="EL",total_days=Decimal("24"),used_days=Decimal("0"),effective_from=date(2020,1,1)))
    await db.commit()
    result=await run_monthly_leave_accrual(db,company_id=cid)
    assert result["accrued"]==1 and not result["errors"], result
    current=await db.get(LeaveBalance,ids[0],populate_existing=True)
    assert current.allocated_days==Decimal("22") and current.balance_days==Decimal("9.50")
