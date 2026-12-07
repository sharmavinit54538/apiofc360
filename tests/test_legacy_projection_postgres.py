from datetime import date
from decimal import Decimal
import uuid
import pytest
from app.models.exit import EmployeeExit, FnfSettlement
from app.models.payroll_models import FullAndFinalSettlement
from app.services.payroll.full_and_final_service import FullAndFinalService
from test_financial_registry_postgres import registry_session
from test_fnf_remaining_posting_postgres import seed


@pytest.mark.asyncio
async def test_legacy_projection_full_sample(registry_session):
    db=registry_session;args,_=await seed(db)
    owner=await db.get(FullAndFinalSettlement,args['fnf_id'])
    ex=EmployeeExit(id=uuid.uuid4(), company_id=owner.company_id, employee_id=owner.employee_id,
        last_working_date=owner.last_working_date,reason='synthetic projection',personal_email='sample@example.test',personal_phone='0000000000')
    db.add(ex);await db.flush();owner.exit_id=ex.id
    legacy=FnfSettlement(id=uuid.uuid4(),exit_id=ex.id);db.add(legacy);await db.flush()
    data=dict(last_salary='2000.00',pending_salary_paise=10001,prorated_salary_paise=10002,arrears_paise=300,
        leave_encashment_paise=500,gratuity_paise=200,bonus_paise=1000,incentives_paise=420,notice_payout_paise=101,
        reimbursements_paise=222,notice_recovery_paise=100,asset_recovery_paise=200,total_loan_recovery_paise=7500,
        salary_advance_recovery_paise=2500,loan_recovery_paise=5000,statutory_pf_paise=1200,statutory_esi_paise=200,
        professional_tax_paise=100,tds_paise=300,other_deductions_paise=200)
    data.update(gross_earnings_paise=22746,total_deductions_paise=9800,net_payable_paise=12946)
    owner.settlement_breakup=data
    owner.gross_earnings_paise=22746; owner.total_deductions_paise=9800; owner.net_payable_paise=12946; owner.payment_evidence='synthetic evidence'
    await FullAndFinalService.sync_exit_projection(db,owner);await db.commit()
    row=await db.get(FnfSettlement,legacy.id,populate_existing=True)
    assert row.payroll_settlement_id==owner.id and row.last_salary==Decimal('2000.00')
    assert row.pending_salary==Decimal('203.03') and row.leave_encashment==Decimal('5.00')
    assert row.gratuity==Decimal('2.00') and row.bonus==Decimal('10.00') and row.incentives==Decimal('5.21')
    assert row.notice_recovery==Decimal('1.00') and row.asset_recovery==Decimal('2.00')
    assert row.loan_recovery==Decimal('75.00') and row.other_deductions==Decimal('20.00')
    assert row.net_payable_amount==Decimal('129.46') and row.payment_remarks=='synthetic evidence'
    assert row.settlement_breakup['reimbursements_paise']==222
