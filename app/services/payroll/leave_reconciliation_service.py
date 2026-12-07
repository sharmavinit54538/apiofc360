"""Tenant-scoped review report and explicit correction of comparable leave balances.

The policy ledger is the normal leave-request source (LeaveBalanceCalculator).
It is NOT automatically authoritative for independent accrual or FnF ledgers.
No missing rows, carry-forward, encashed quantities or entitlements are invented.
The caller owns the transaction and must enforce endpoint-level permissions.
"""
from collections import defaultdict
from datetime import date
import json
from uuid import UUID
from sqlalchemy import or_, select
from app.core.exceptions import ConflictException, NotFoundException
from app.models.audit_log import create_audit_entry
from app.models.employee import Employee
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.leave_balance import LeaveBalance
from app.models.settings_models import LeaveSettings
from app.models.user import User
from app.services.payroll.legacy_balance_guard import assert_leave_unowned
from app.services.payroll.leave_reconciliation_values import compare, days


def policy_snapshot(row):
    return {'id': str(row.id), 'total_days': str(row.total_days), 'used_days': str(row.used_days),
            'effective_from': str(row.effective_from), 'effective_to': str(row.effective_to)}


def balance_snapshot(row):
    return {'id': str(row.id), 'year': row.year, **{k: None if getattr(row,k) is None else str(getattr(row,k))
        for k in ('allocated_days','used_days','carried_forward_days','encashed_days','balance_days')}}


class LeaveReconciliationService:
    @classmethod
    async def report(cls, session, *, company_id, as_of, year, employee_id=None, lock=False):
        if not isinstance(company_id, UUID) or not company_id.int or type(as_of) is not date or type(year) is not int or year not in (as_of.year, as_of.year-1):
            raise ValueError('Explicit tenant, date and applicable leave year required')
        if lock and employee_id is None:
            raise ValueError('Lock only an individual scoped employee')
        scope = [Employee.company_id == company_id, Employee.is_deleted.is_(False)]
        if employee_id is not None:
            scope.append(Employee.id == employee_id)
        p = select(EmployeeLeavePolicy).join(Employee, Employee.id == EmployeeLeavePolicy.employee_id).where(*scope,
            or_(EmployeeLeavePolicy.effective_from.is_(None),EmployeeLeavePolicy.effective_from<=as_of),
            or_(EmployeeLeavePolicy.effective_to.is_(None),EmployeeLeavePolicy.effective_to>=as_of)).order_by(EmployeeLeavePolicy.id)
        b = select(LeaveBalance).join(Employee, Employee.id == LeaveBalance.employee_id).where(*scope,
            or_(LeaveBalance.year == year,LeaveBalance.year.is_(None))).order_by(LeaveBalance.id)
        if lock:
            p = p.with_for_update(of=EmployeeLeavePolicy)
            b = b.with_for_update(of=LeaveBalance)
        policies, balances = defaultdict(list), defaultdict(list)
        bad_scope = set()
        for row in (await session.scalars(p.execution_options(populate_existing=True))).all():
            policies[(row.employee_id,row.leave_type)].append(policy_snapshot(row))
        for row in (await session.scalars(b.execution_options(populate_existing=True))).all():
            key = (row.employee_id,row.leave_type)
            if row.company_id != company_id:
                bad_scope.add(key)
            else:
                balances[key].append(balance_snapshot(row))
        reports = []
        for key in sorted(policies.keys() | balances.keys() | bad_scope,key=lambda k:(str(k[0]),k[1])):
            a_rows, b_rows = policies[key], balances[key]
            result = compare(a_rows,b_rows)
            if key in bad_scope:
                result.update(status='SCOPE_MISMATCH', can_correct=False, delta=None)
            reports.append({'employee_id':str(key[0]),'leave_type':key[1], 'year':year, 'as_of':as_of.isoformat(),
                **result,'policy_evidence':a_rows,'balance_evidence':b_rows})
        return reports

    @classmethod
    async def apply_correction(cls, session, *, company_id, actor_id, expected, reason):
        if not isinstance(reason,str) or not reason.strip() or len(reason)>500:
            raise ValueError('Explicit correction reason required (1–500 characters)')
        if not isinstance(company_id, UUID) or not company_id.int or not isinstance(actor_id,UUID) or not actor_id.int:
            raise ValueError('Explicit tenant and actor required')
        actor = await session.scalar(select(User).where(User.id == actor_id,User.company_id == company_id,User.is_active.is_(True)))
        if actor is None or str(getattr(actor.role,'value',actor.role)).lower() not in {'org_owner','hr_admin','hr_manager','admin','company_admin'}:
            raise NotFoundException(message='Authorized organization actor required')
        # Apply only to the current configured leave year; historical report
        # dates must not be used to overwrite today's active balance.
        today = date.today()
        settings = await session.scalar(select(LeaveSettings).where(LeaveSettings.company_id == company_id))
        start_month = settings.leave_year_start_month if settings else 1
        year = today.year if today.month >= start_month else today.year-1
        if expected['as_of'] != today.isoformat() or expected['year'] != year:
            raise ConflictException(message='Apply only to the current configured leave year.',code='LEAVE_RECONCILIATION_PERIOD')
        emp = UUID(expected['employee_id'])
        async with session.begin_nested():
            await assert_leave_unowned(session,company_id,emp)
            reports = await cls.report(session,company_id=company_id,as_of=date.fromisoformat(expected['as_of']),year=expected['year'],employee_id=emp,lock=True)
            row = next((r for r in reports if r['leave_type']==expected['leave_type']),None)
            if row != expected or not row or not row['can_correct']:
                raise ConflictException(message='Stale or non-comparable leave reconciliation; review source ledgers.',code='LEAVE_RECONCILIATION_REVIEW_REQUIRED')
            balance = await session.scalar(select(LeaveBalance).where(LeaveBalance.id==UUID(row['balance_evidence'][0]['id']),
                LeaveBalance.company_id==company_id,LeaveBalance.employee_id==emp).with_for_update().execution_options(populate_existing=True))
            if balance is None:
                raise NotFoundException(message='Scoped leave balance not found')
            balance.balance_days = days(row['ledger_a_balance'])
            session.add(create_audit_entry('LEAVE_LEDGER_CORRECTED', company_id, actor_id, entity_type='LeaveBalance', entity_id=str(balance.id),
                details=reason.strip(), metadata_json=json.dumps({'before':row,'after_balance':str(balance.balance_days)})))
            await session.flush()
        return {'employee_id':str(emp),'leave_type':row['leave_type'],'corrected_balance':str(balance.balance_days)}
