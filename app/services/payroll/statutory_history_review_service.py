"""Read existing paid payslip history. A payslip is not statutory remittance proof."""
from sqlalchemy import select
from app.models.payroll import Payslip, PayrollRun
from app.services.payroll.fnf_remaining_source_evidence import exact_paise
from app.services.payroll.statutory_review_values import history_review


async def review(session, *, company_id, employee_id, joining_date, as_of, current):
    fy_year=as_of.year-(as_of.month<4)
    rows=(await session.execute(select(Payslip,PayrollRun).join(PayrollRun,PayrollRun.id==Payslip.payroll_run_id).where(
        Payslip.company_id==company_id,Payslip.employee_id==employee_id,PayrollRun.company_id==company_id,
        Payslip.period_year.in_((fy_year,fy_year+1)),Payslip.currency=='INR',Payslip.payment_status=='PAID',
        Payslip.payment_date<=as_of,PayrollRun.status.notin_(('CANCELLED','VOID','REJECTED'))))).all()
    history=[]
    for slip,run in rows:
        history.append(dict(month=f'{slip.period_year:04d}-{slip.period_month:02d}',source_id=str(slip.id),amounts={
            'PF':exact_paise(slip.employee_pf,'PF'), 'ESI':exact_paise(slip.employee_esi,'ESI'),
            'PT':exact_paise(slip.professional_tax,'PT'), 'TDS':exact_paise(slip.tds,'TDS'),
            # Bonus aggregate does not establish statutory bonus and regular
            # payslip has no separate gratuity/leave-encashment history column.
            'GRATUITY':None,'BONUS':None,'LEAVE_ENCASHMENT':None}))
    report=history_review(joining_date=joining_date,as_of=as_of,current=current,history=history)
    report['history_basis']='PAID_PAYSLIP_DEDUCTIONS_ONLY_NOT_STATUTORY_REMITTANCE'
    return report
