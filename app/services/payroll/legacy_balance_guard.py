"""Conservative guards for cooperating leave/loan writers. No source release."""
from sqlalchemy import select
from app.models.employee import Employee
from app.models.payroll_models import PayrollFinancialSource
from app.core.exceptions import ConflictException, NotFoundException


async def lock_leave_scope(session, company_id, employee_id):
    # FnF remaining posting already locks this exact employee row before
    # reading sources. Keep that lock until the outer commit/rollback.
    row = await session.scalar(select(Employee.id).where(
        Employee.id == employee_id, Employee.company_id == company_id,
        Employee.is_deleted.is_(False)).with_for_update())
    if row is None:
        raise NotFoundException(message='Employee not found in organization.')


async def assert_leave_unowned(session, company_id, employee_id):
    await lock_leave_scope(session, company_id, employee_id)
    registered = await session.scalar(select(PayrollFinancialSource.id).where(
        PayrollFinancialSource.company_id == company_id,
        PayrollFinancialSource.employee_id == employee_id,
        PayrollFinancialSource.source_type == 'LEAVE_ENCASHMENT').limit(1))
    if registered is not None:
        raise ConflictException(message='Leave has registered settlement ownership; reconcile before changing it.',
                                code='LEAVE_FINANCIAL_SOURCE_OWNED')


async def assert_loan_unowned(session, company_id, loan):
    # Caller must hold scoped loan FOR UPDATE. A legacy NULL company is
    # allowed only after the caller established employee tenant scope.
    if company_id is None or loan.company_id not in (None, company_id):
        raise NotFoundException(message='Loan not found in organization.')
    registered = await session.scalar(select(PayrollFinancialSource.id).where(
        PayrollFinancialSource.company_id == company_id,
        PayrollFinancialSource.source_type == 'LOAN_RECOVERY',
        PayrollFinancialSource.source_id == loan.id).limit(1))
    if registered is not None:
        raise ConflictException(message='Loan has registered settlement ownership; reconcile before recovery.',
                                code='LOAN_FINANCIAL_SOURCE_OWNED')
