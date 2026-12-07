from decimal import Decimal
import pytest
from sqlalchemy import select
from app.core.exceptions import ConflictException
from app.models.leave_balance import LeaveBalance
from app.models.payroll_models import EmployeeYTDSalary
from app.services.data_migration_service import DataMigrationService
from test_financial_registry_postgres import registry_session
from test_fnf_remaining_posting_postgres import seed

@pytest.mark.asyncio
async def test_bulk_ytd_fields_and_stale_rollback(registry_session):
    db=registry_session
    args,ids=await seed(db)
    leave=await db.get(LeaveBalance,ids[0]); cid=leave.company_id; employee_id=leave.employee_id
    service=DataMigrationService(db)
    rows=[dict(employee_uuid=str(employee_id),period_month=m,period_year=2025,
        financial_year='2025-2026',gross_earnings='1000.01',arrears='20',pf='20.01',esi='10',pt='5',lwf='1',tds='50',total_deductions='100.01',net_pay='900') for m in range(4,7)]
    batch=await service.validate_payload(company_id=cid,migration_type='YTD_SALARY',rows=rows)
    assert batch.status=='VALIDATED',batch.validation_errors_json
    bid=batch.id
    await service.commit_batch(bid,company_id=cid)
    ledgers=(await db.scalars(select(EmployeeYTDSalary).where(EmployeeYTDSalary.employee_id==employee_id).order_by(EmployeeYTDSalary.period_month))).all()
    assert len(ledgers)==3
    for m, row in zip(range(4,7),ledgers):
        assert (row.company_id,row.employee_id,row.financial_year,row.period_month,row.period_year,row.source,row.migration_batch_id)==(cid,employee_id,'2025-2026',m,2025,'E5_MIGRATION',bid)
        assert (row.gross_earnings_paise,row.arrears_paise,row.pf_paise,row.esi_paise,row.pt_paise,row.lwf_paise,row.tds_paise,row.total_deductions_paise,row.net_pay_paise)==(100001,2000,2001,1000,500,100,5000,10001,90000)
    rid=ledgers[0].id; ledgers[0].arrears_paise+=1;await db.commit()
    with pytest.raises(ConflictException): await service.rollback_batch(bid,company_id=cid)
    await db.rollback()
    assert (await db.get(EmployeeYTDSalary,rid)).arrears_paise==2001
    row=await db.get(EmployeeYTDSalary,rid);row.arrears_paise=2000;await db.commit()
    assert (await service.rollback_batch(bid,company_id=cid)).status=='ROLLED_BACK'
    assert not (await db.scalars(select(EmployeeYTDSalary).where(EmployeeYTDSalary.employee_id==employee_id))).all()
