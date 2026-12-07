"""Restricted whole-settlement reversal for new remaining-only review postings.
Not a production API. Original source/reservation rows stay consumed and cannot
be reused. No bank recovery or linked exit projection; no commit inside service.
"""
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import select, inspect
from fastapi import HTTPException
from app.models.employee import Employee
from app.models.payroll import AdvanceLoanInstallment, PayrollAuditLog
from app.models.payroll_models import (FullAndFinalSettlement, PayrollFinancialSource,
    PayrollFinancialReservation, PayrollFinancialReversal, PayrollPaymentTransaction)
from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService as R
from app.services.payroll.fnf_source_posting_service import FnfSourcePostingService as P
from app.services.payroll.salary_ownership_service import SalaryOwnershipService as S
from app.services.payroll.review_reversal_values import canonical, restoration


def row_image(row):
    # All mapped scalar business fields, not relationships. Timestamp updated_at
    # is excluded because the original posting itself updates it.
    return {a.key: canonical(getattr(row,a.key)) for a in inspect(type(row)).column_attrs
            if a.key != 'updated_at'}


class FinancialReversalService:
    @classmethod
    async def reverse_review_settlement(cls, session, *, company_id, fnf_id, requested_by,
                                        approved_by, reason, operation_id):
        from app.services.payroll.fnf_remaining_posting_service import FnfRemainingPostingService, TYPES
        for value in (company_id, fnf_id, requested_by, approved_by, operation_id): R.require_uuid(value)
        if requested_by == approved_by:
            raise HTTPException(403, 'Independent reversal approver required.')
        if not isinstance(reason,str) or not 5 <= len(reason.strip()) <= 500:
            raise HTTPException(422, 'Reversal reason must be 5–500 characters.')
        reason = reason.strip()
        if session.new or session.dirty or session.deleted:
            R.conflict('REVERSAL_DIRTY_TRANSACTION','Start with a clean transaction.')
        await FnfRemainingPostingService._review_only(session)
        async with session.begin_nested():
            owner = await session.scalar(select(FullAndFinalSettlement).where(
                FullAndFinalSettlement.id == fnf_id, FullAndFinalSettlement.company_id == company_id
            ).with_for_update().execution_options(populate_existing=True))
            if owner is None: raise HTTPException(404,'Settlement not found.')
            await P._actor(session,company_id,requested_by)
            await P._actor(session,company_id,approved_by)
            if owner.exit_id is not None or not owner.finalized_at or not owner.finalized_by:
                R.conflict('REVERSAL_SCOPE','Only standalone review settlements are supported.')
            if owner.paid_amount_paise != 0 or owner.payment_status not in {'PENDING','UNPAID'} or any(
                getattr(owner,k) is not None for k in ('payment_reference','payment_utr','payment_evidence','payment_date',
                    'payment_initiated_at','payment_initiated_by','payment_confirmed_at','payment_confirmed_by','settled_at')):
                R.conflict('REVERSAL_PAYMENT_REVIEW','Payment or initiation evidence requires bank reconciliation.')
            if await session.scalar(select(PayrollPaymentTransaction.id).where(
                PayrollPaymentTransaction.fnf_id == fnf_id).limit(1)) is not None:
                R.conflict('REVERSAL_PAYMENT_REVIEW','A payment ledger exists; bank reconciliation required.')
            await S.acquire(session,company_id=company_id,start=owner.last_working_date,end=owner.last_working_date)
            if await session.scalar(select(Employee.id).where(Employee.id==owner.employee_id,
                Employee.company_id==company_id).with_for_update()) is None:
                R.conflict('REVERSAL_SCOPE','Employee scope changed.')
            br = owner.settlement_breakup or {}
            manifest = br.get('financial_sources')
            if not isinstance(manifest,list) or not manifest or br.get('calculation_is_provisional') is not False or br.get('finalization_blockers') or br.get('withheld_financial_sources'):
                R.conflict('REVERSAL_MANIFEST','Reconciled manifest required.')
            pairs=(await session.execute(select(PayrollFinancialSource,PayrollFinancialReservation).join(
                PayrollFinancialReservation,PayrollFinancialReservation.financial_source_id==PayrollFinancialSource.id
                ).where(PayrollFinancialReservation.fnf_settlement_id==fnf_id)
                .order_by(PayrollFinancialSource.source_type,PayrollFinancialSource.source_id)
                .with_for_update().execution_options(populate_existing=True))).all()
            if len(pairs)!=len(manifest): R.conflict('REVERSAL_MANIFEST','Incomplete reservation set.')
            model_map={v[0]:v[1] for v in TYPES.values()}
            entries=[]; seen=set(); prior=[]
            for source,res in pairs:
                snap=source.source_snapshot
                if (source.company_id!=company_id or source.employee_id!=owner.employee_id or res.company_id!=company_id or
                    res.employee_id!=owner.employee_id or res.owner_type!='FNF_SETTLEMENT' or res.status!='CONSUMED' or
                    source.currency!='INR' or res.consumed_amount_paise!=source.amount_paise or source.amount_paise<=0 or
                    source.source_type not in model_map or not isinstance(snap,dict) or R.digest(snap)!=source.source_version):
                    R.conflict('REVERSAL_MANIFEST','Registry ownership or fingerprint mismatch.')
                item=snap.get('manifest'); identity=(source.source_type,source.source_id)
                if item not in manifest or identity in seen or not isinstance(item,dict) or item.get('id')!=str(source.source_id) or item.get('amount_paise')!=source.amount_paise or TYPES.get(item.get('type'),(None,))[0]!=source.source_type:
                    R.conflict('REVERSAL_MANIFEST','Manifest identity mismatch.')
                seen.add(identity)
                key=R.digest(['FNF_REVIEW_REVERSAL',str(operation_id),str(res.id)])
                old=(await session.scalars(select(PayrollFinancialReversal).where(
                    PayrollFinancialReversal.reservation_id==res.id).with_for_update())).all()
                if old:
                    if len(old)!=1 or old[0].company_id!=company_id or old[0].idempotency_key!=key or old[0].requested_by!=requested_by or old[0].approved_by!=approved_by or old[0].reversal_reason!=reason or old[0].reversal_amount_paise!=-source.amount_paise:
                        R.conflict('REVERSAL_ALREADY_EXISTS','Source already has reversal history.')
                    prior.append(old[0].id)
                entries.append((source,res,snap,key))
            if prior:
                if owner.status!='REVERSED' or len(prior)!=len(entries):
                    R.conflict('REVERSAL_INCONSISTENT','Partial reversal history requires reconciliation.')
                return prior
            if owner.status!='FINALIZED': R.conflict('REVERSAL_OWNER_STATE','Finalized unpaid settlement required.')
            planned=[]
            for source,res,snap,key in entries:
                model=model_map[source.source_type]
                row=await session.scalar(select(model).where(model.id==source.source_id,model.company_id==company_id,
                    model.employee_id==owner.employee_id).with_for_update().execution_options(populate_existing=True))
                if row is None: R.conflict('REVERSAL_STALE_SOURCE','Original source not found.')
                try:
                    changes=restoration(source.source_type,row_image(row),snap.get('reversal_before'),snap.get('reversal_after'))
                except (ValueError,TypeError,ArithmeticError) as exc:
                    R.conflict('REVERSAL_STALE_SOURCE',str(exc))
                inst=None
                if source.source_type=='LOAN_RECOVERY':
                    installments=(await session.scalars(select(AdvanceLoanInstallment).where(
                        AdvanceLoanInstallment.loan_id==row.id).with_for_update().execution_options(populate_existing=True))).all()
                    from app.services.payroll.fnf_remaining_source_evidence import loan_evidence
                    own = [i for i in installments if i.fnf_settlement_id == owner.id]
                    historical = [i for i in installments if i.fnf_settlement_id != owner.id]
                    try:
                        current = loan_evidence(row, installments)
                        approved_history = snap['manifest']['evidence']['installments']
                        # Compare the original chronological rows without the new FnF debit.
                        current_history = [i for i in current['installments'] if i['fnf_settlement_id'] != str(owner.id)]
                        if (len(own) != 1 or current['issues'] or current_history != approved_history
                            or len(historical) != len(approved_history) or own[0].pay_cycle_id is not None
                            or own[0].status != 'DEDUCTED' or own[0].emi_amount != Decimal(source.amount_paise)/100
                            or own[0].balance_after != row.outstanding_balance
                            or (own[0].period_year, own[0].period_month) != (owner.last_working_date.year, owner.last_working_date.month)):
                            raise ValueError('Loan installment history changed.')
                    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
                        R.conflict('REVERSAL_STALE_SOURCE', str(exc))
                    inst = own[0]
                planned.append((source,res,row,changes,inst,key))
            ids=[]
            for source,res,row,changes,inst,key in planned:
                for field,value in changes.items(): setattr(row,field,value)
                # Award status remains on hold because registry release/reuse is
                # deliberately unsupported even after financial compensation.
                if source.source_type in {'BONUS_AWARD','REIMBURSEMENT_CLAIM'}:
                    row.status='FNF_REVERSED'
                # Preserve original loan deduction evidence; no destructive delete.
                if inst is not None: inst.status='REVERSED'
                reversal=PayrollFinancialReversal(id=uuid.uuid4(),company_id=company_id,reservation_id=res.id,
                    reversal_amount_paise=-source.amount_paise,currency='INR',reversal_reason=reason,
                    idempotency_key=key,requested_by=requested_by,approved_by=approved_by)
                session.add(reversal);ids.append(reversal.id)
                session.add(PayrollAuditLog(company_id=company_id,entity_type='FinancialReservation',entity_id=res.id,
                    actor_id=approved_by,action='REVIEW_SOURCE_REVERSED',reason=reason,
                    extra_data={'reversal_id':str(reversal.id),'original_amount_paise':source.amount_paise,
                    'source_id':str(source.id),'ownership_retained':True,'payment_verified':False}))
            owner.status='REVERSED'
            session.add(PayrollAuditLog(company_id=company_id,entity_type='FullAndFinalSettlement',entity_id=owner.id,
                actor_id=approved_by,action='REVIEW_SETTLEMENT_REVERSED',old_status='FINALIZED',new_status='REVERSED',
                reason=reason,extra_data={'requested_by':str(requested_by),'operation_id':str(operation_id)}))
            await session.flush()
            return ids
