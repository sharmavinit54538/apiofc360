"""Phase 2C-B review adapter: actual database mutations, disposable DB only.

No API caller. Not statutory or historical payment authorization. Do not remove
review DB guard until ALL legacy writers and shared origin identities are coordinated.
Supports isolated historical and explicitly approved partial debit review.
The residual stays registry-held; no reusable source slices or production API.
"""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import os
import uuid

from fastapi import HTTPException
from sqlalchemy import select, text
from app.models.employee import Employee
from app.models.leave_balance import LeaveBalance
from app.models.payroll import (AdvanceLoan, AdvanceLoanInstallment, BonusAward,
    ReimbursementClaim, PayrollAttendanceInput, PayrollAuditLog)
from app.models.payroll_models import (ArrearLedger, VariableInput, FullAndFinalSettlement,
    PayrollPeriod)
from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService as R
from app.services.payroll.salary_ownership_service import SalaryOwnershipService as S
from app.services.payroll.fnf_source_posting_service import FnfSourcePostingService as P
from app.services.payroll.full_and_final_service import FullAndFinalService as F
from app.services.payroll.fnf_remaining_source_evidence import (exact_paise,
    leave_evidence, award_hold)

TYPES = {'leave_balance': ('LEAVE_ENCASHMENT', LeaveBalance),
         'advance_loan': ('LOAN_RECOVERY', AdvanceLoan),
         'bonus_award': ('BONUS_AWARD', BonusAward),
         'reimbursement_claim': ('REIMBURSEMENT_CLAIM', ReimbursementClaim)}


from app.services.payroll.fnf_remaining_posting_values import leave_delta, loan_delta


class FnfRemainingPostingService:
    @staticmethod
    async def _review_only(session):
        if (os.getenv('PAYROLL_TEST_DISPOSABLE') != '1' or session.get_bind().dialect.name != 'postgresql'
            or await session.scalar(text('SELECT current_database()')) != 'payroll_verify_f0d28ca51a70'):
            raise HTTPException(status_code=503, detail='Remaining posting adapter is restricted to disposable review DB.')

    @classmethod
    async def _plan(cls, session, owner, period, entry):
        kind, row_id, amount, item = entry
        _, model = TYPES[kind]
        row = await session.scalar(select(model).where(model.id == row_id,
            model.company_id == owner.company_id, model.employee_id == owner.employee_id)
            .with_for_update().execution_options(populate_existing=True))
        if row is None:
            raise HTTPException(status_code=404, detail='Source not found in settlement scope.')
        if (str(row.updated_at or '') != item.get('updated_at') or
            str(getattr(row,'status','') or '') != item.get('status')):
            R.conflict('FNF_STALE_SOURCE','Source changed after approval.')
        evidence = item.get('evidence')
        if not isinstance(evidence, dict):
            R.conflict('FNF_EVIDENCE_REQUIRED','Exact source evidence required.')
        br = owner.settlement_breakup
        try:
            if kind == 'leave_balance':
                fy = owner.last_working_date.year - (owner.last_working_date.month < 4)
                if row.year != fy or item.get('period') != str(fy):
                    raise ValueError('Leave balance FY mismatch.')
                # Review fixture uses exact approved wage paise; real salary/tax
                # authority must be implemented before this adapter is enabled.
                wage = br.get('review_basic_monthly_paise' if row.encashment_base == 'BASIC' else 'review_gross_monthly_paise')
                changes = leave_delta(row,evidence,amount,wage)
                field = 'leave_encashment_paise'
            elif kind == 'advance_loan':
                installments = (await session.scalars(select(AdvanceLoanInstallment).where(
                    AdvanceLoanInstallment.loan_id == row.id).order_by(AdvanceLoanInstallment.id)
                    .with_for_update().execution_options(populate_existing=True))).all()
                if item.get('period') is not None or (row.start_from_year,row.start_from_month) > (period.period_year,period.period_month):
                    raise ValueError('Loan recovery start date is future.')
                changes = loan_delta(row, installments, evidence, amount,
                    period=(period.period_year, period.period_month),
                    allow_partial=br.get('review_allow_partial_loan_recovery') is True)
                await P._actor(session, owner.company_id, row.approved_by)
                field = 'salary_advance_recovery_paise' if str(row.loan_type).upper() == 'ADVANCE' else 'loan_recovery_paise'
            else:
                reimbursement = kind == 'reimbursement_claim'
                if award_hold(row, aliases_present=False, reimbursement=reimbursement):
                    raise ValueError('Award ownership or approval is unresolved.')
                expected = {'approved_by':str(row.approved_by),'approved_at':str(row.approved_at)}
                if reimbursement:
                    expected.update(payout_mode=str(row.payout_mode),currency=str(row.currency))
                    if (row.deleted_at is not None or row.currency != 'INR' or row.claim_date > owner.last_working_date
                        or row.payout_mode != 'CYCLE' or item.get('period') != str(row.claim_date)):
                        raise ValueError('Reimbursement requires standalone/currency/date reconciliation.')
                else:
                    expected['bonus_plan_id'] = str(row.bonus_plan_id) if row.bonus_plan_id else None
                    if item.get('period') is not None or row.created_at.date() > owner.last_working_date:
                        raise ValueError('Bonus period requires reconciliation.')
                if evidence != expected or exact_paise(row.amount,'award') != amount:
                    raise ValueError('Award evidence or amount changed.')
                if await session.scalar(select(Employee.id).where(Employee.id == owner.employee_id,
                    Employee.company_id == owner.company_id)) is None:
                    raise ValueError('Employee scope mismatch.')
                await P._actor(session, owner.company_id, row.approved_by)
                # Posting is NOT payment. Legacy writers are not coordinated yet.
                changes = {'status':'FNF_POSTED'}
                field = 'reimbursements_paise' if reimbursement else 'bonus_paise'
        except (ValueError, TypeError, ArithmeticError) as exc:
            R.conflict('FNF_REMAINING_SOURCE_REVIEW',str(exc))
        return row, changes, field

    @classmethod
    @asynccontextmanager
    async def posting_transaction(cls,session,*,company_id,fnf_id,actor_id,period_id):
        for value in (company_id,fnf_id,actor_id,period_id): R.require_uuid(value)
        if session.new or session.dirty or session.deleted:
            R.conflict('FNF_DIRTY_TRANSACTION','Start with a clean transaction.')
        await cls._review_only(session)
        async with session.begin_nested():
            owner = await session.scalar(select(FullAndFinalSettlement).where(
                FullAndFinalSettlement.id==fnf_id,FullAndFinalSettlement.company_id==company_id)
                .with_for_update().execution_options(populate_existing=True))
            if owner is None: raise HTTPException(status_code=404,detail='Settlement not found.')
            if (owner.status!='APPROVED' or owner.payment_status not in {'PENDING','UNPAID'} or
                owner.paid_amount_paise!=0 or owner.finalized_at is not None or not owner.approved_at or
                not owner.created_by or not owner.approved_by):
                R.conflict('FNF_OWNER_STATE','Approved unpaid settlement required.')
            if any(x in (actor_id,owner.approved_by) for x in (owner.created_by,owner.processed_by) if x):
                raise HTTPException(status_code=403,detail='Independent maker/checker required.')
            await P._actor(session,company_id,actor_id)
            await P._actor(session,company_id,owner.approved_by)
            br=F._validate_snapshot(owner)
            if br['calculation_is_provisional'] or br['finalization_blockers'] or br['withheld_financial_sources'] or owner.net_payable_paise<=0:
                R.conflict('FNF_RECONCILIATION_REQUIRED','Unreconciled settlement cannot post.')
            approved_digest=R.digest(br)
            await S.acquire(session,company_id=company_id,start=owner.last_working_date,end=owner.last_working_date)
            emp=await session.scalar(select(Employee).where(Employee.id==owner.employee_id,Employee.company_id==company_id,
                Employee.is_deleted.is_(False)).with_for_update().execution_options(populate_existing=True))
            period=await session.scalar(select(PayrollPeriod).where(PayrollPeriod.id==period_id).with_for_update().execution_options(populate_existing=True))
            if (emp is None or period is None or period.company_id!=company_id or period.legal_entity_id!=emp.legal_entity_id
                or period.period_month!=owner.last_working_date.month or period.period_year!=owner.last_working_date.year
                or period.start_date!=S.month_start(owner.last_working_date) or period.end_date!=S.month_end(owner.last_working_date)
                or period.status!='OPEN' or period.is_locked):
                R.conflict('FNF_SOURCE_PERIOD_MISMATCH','Open scoped exit-month period required.')
            await P._history(session,owner,period)
            # Legacy leave policy and imported leave balance are distinct ledgers.
            # Never consume one while a pending request or independent policy
            # could reserve the same entitlement. Both require reconciliation.
            from app.models.leave import LeaveRequest
            from app.models.employee_leave_policy import EmployeeLeavePolicy
            if any(item.get('type') == 'leave_balance' for item in br['financial_sources'] if isinstance(item,dict)):
                if await session.scalar(select(LeaveRequest.id).where(
                    LeaveRequest.employee_id == emp.id, LeaveRequest.status == 'PENDING').limit(1)) is not None:
                    R.conflict('FNF_PENDING_LEAVE','Pending leave requests require reconciliation.')
                if await session.scalar(select(EmployeeLeavePolicy.id).where(
                    EmployeeLeavePolicy.employee_id == emp.id).limit(1)) is not None:
                    R.conflict('FNF_LEAVE_POLICY_RECONCILIATION','Independent policy balance requires reconciliation.')
            # No mixed source posting until a common finalization orchestrator exists.
            for model in (ArrearLedger,VariableInput,PayrollAttendanceInput):
                if await session.scalar(select(model.id).where(model.company_id==company_id,
                    model.employee_id==emp.id).limit(1)) is not None:
                    R.conflict('FNF_MIXED_SOURCE_REVIEW','Existing arrear/variable/attendance source needs coordinated posting.')
            entries=[]; seen=set()
            for item in br['financial_sources']:
                if not isinstance(item,dict) or item.get('type') not in TYPES:
                    R.conflict('FNF_UNSUPPORTED_SOURCE','Only remaining whole-source postings are supported.')
                if item.get('company_id')!=str(company_id) or item.get('employee_id')!=str(emp.id):
                    R.conflict('FINANCIAL_SCOPE_MISMATCH','Manifest scope mismatch.')
                try: row_id=R.require_uuid(uuid.UUID(item['id']))
                except (ValueError,TypeError,KeyError,AttributeError): R.conflict('FNF_SOURCE_ID_REQUIRED','Exact source ID required.')
                kind=item['type']; amount=R.amount(item.get('amount_paise'))
                if amount<=0 or (kind,row_id) in seen:
                    R.conflict('FNF_DUPLICATE_OR_INVALID_SOURCE','Positive unique source required.')
                seen.add((kind,row_id)); entries.append((kind,row_id,amount,item))
            if not entries: R.conflict('FNF_EMPTY_SOURCES','At least one source required.')
            # Conservative completeness: every current candidate must appear.
            candidates=set()
            for kind,(_,model) in TYPES.items():
                stmt=select(model).where(model.company_id==company_id,model.employee_id==emp.id)
                rows=(await session.scalars(stmt.order_by(model.id).with_for_update().execution_options(populate_existing=True))).all()
                for row in rows:
                    if kind=='leave_balance':
                        if row.encashable is not False and Decimal(leave_evidence(row)['candidate_days'])>0:
                            candidates.add((kind,row.id))
                    elif kind=='advance_loan':
                        if row.status=='ACTIVE' and row.outstanding_balance!=0: candidates.add((kind,row.id))
                    elif row.status in {'APPROVED','QUEUED','PAYROLL_APPROVED'} and row.amount!=0:
                        candidates.add((kind,row.id))
            if candidates!=seen: R.conflict('FNF_SOURCE_SET_MISMATCH','Current source set differs from manifest.')
            totals={key:0 for key in ('leave_encashment_paise','loan_recovery_paise','salary_advance_recovery_paise','bonus_paise','reimbursements_paise')}
            planned=[]
            for entry in sorted(entries,key=lambda x:(x[0],str(x[1]))):
                row,changes,field=await cls._plan(session,owner,period,entry)
                totals[field]+=entry[2]; planned.append((entry,row,changes,field))
            totals['total_loan_recovery_paise']=totals['loan_recovery_paise']+totals['salary_advance_recovery_paise']
            if any(type(br.get(key)) is not int or br[key]!=amount for key,amount in totals.items()):
                R.conflict('FNF_SOURCE_TOTAL_MISMATCH','Source totals differ from approved amounts.')
            if any(br[key] for key in ('pending_salary_paise','prorated_salary_paise','arrears_paise','gratuity_paise',
                    'incentives_paise','notice_payout_paise','notice_recovery_paise','asset_recovery_paise',
                    'statutory_pf_paise','statutory_esi_paise','professional_tax_paise','tds_paise','other_deductions_paise')):
                R.conflict('FNF_MIXED_SOURCE_REVIEW','Remaining-only review snapshot required.')
            reservations=[]
            for entry,row,changes,field in planned:
                kind,row_id,amount,item=entry
                from app.services.payroll.financial_reversal_service import row_image
                from app.services.payroll.review_reversal_values import canonical
                before=row_image(row)
                after=dict(before,**{k:canonical(v) for k,v in changes.items()})
                snap={'manifest':item,'changes':{k:str(v) if v is not None else None for k,v in changes.items()},
                      'component':field,'reversal_before':before,'reversal_after':after}
                reservations.append(await P._reserve(session,owner,emp,period,(TYPES[kind][0],row_id,period.id,amount,item),snap,actor_id))
            await session.flush()
            yield owner
            if (owner.status!='FINALIZED' or owner.finalized_by!=actor_id or owner.finalized_at is None or
                owner.paid_amount_paise!=0 or owner.payment_status not in {'PENDING','UNPAID'} or R.digest(owner.settlement_breakup)!=approved_digest):
                R.conflict('FNF_FINALIZATION_NOT_ATOMIC','Unchanged unpaid finalization required.')
            F._validate_snapshot(owner)
            now=datetime.now(timezone.utc)
            for (entry,row,changes,field),res in zip(planned,reservations):
                if session.is_modified(row): R.conflict('FNF_STALE_SOURCE','Source mutated by caller.')
                _, fresh_changes, fresh_field = await cls._plan(session, owner, period, entry)
                if fresh_changes != changes or fresh_field != field:
                    R.conflict('FNF_STALE_SOURCE','Source changed during posting.')
                for key,value in changes.items(): setattr(row,key,value)
                if entry[0]=='advance_loan':
                    session.add(AdvanceLoanInstallment(id=uuid.uuid4(),loan_id=row.id,fnf_settlement_id=owner.id,
                        period_month=period.period_month,period_year=period.period_year,emi_amount=Decimal(entry[2])/100,
                        balance_after=changes['outstanding_balance'],status='DEDUCTED'))
                res.status='CONSUMED';res.consumed_amount_paise=res.reserved_amount_paise;res.consumed_at=now
                session.add(PayrollAuditLog(entity_type='FinancialReservation',entity_id=res.id,company_id=company_id,
                    actor_id=actor_id,action='SOURCE_CONSUMED',old_status='RESERVED',new_status='CONSUMED',
                    extra_data={'fnf_id':str(fnf_id),'source_id':str(res.financial_source_id),'amount_paise':entry[2],'payment_verified':False}))
            await session.flush()
