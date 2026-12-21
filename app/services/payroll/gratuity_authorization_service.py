"""Distinct finance sign-off tied to the immutable reviewed FnF snapshot.

The reviewer attests evidence held by the employer. A reference is NOT a
machine-verified document. This authorization is neither payment confirmation
nor approval of tax, other statutory liabilities or unsupported wage changes.
"""
import hashlib
import json
import re
from datetime import UTC
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.models.employee import Employee
from app.models.fnf_gratuity_authorization import FnfGratuityAuthorization as Authorization
from app.models.user import User
from app.services.payroll.fnf_gratuity_values import STATUTORY_CAP_2026
from app.services.payroll.fnf_remaining_source_evidence import exact_paise

REVIEWER_ROLES = frozenset({'finance_admin', 'cfo', 'org_owner'})
# Only these reasons may be resolved by the attested entitlement review.
# Tax, independent statutory reconciliation, and all source ownership gates remain.
ATTESTABLE = frozenset({
    'GRATUITY_CONTINUOUS_SERVICE_REQUIRES_EVIDENCE',
    'GRATUITY_LAST_DRAWN_STATUTORY_WAGES_REQUIRE_REVIEW',
    'GRATUITY_EXCEPTION_EVENT_REQUIRES_EVIDENCE',
    'GRATUITY_BENEFICIARY_REVIEW_REQUIRED',
    'GRATUITY_DISABLEMENT_WAGE_HISTORY_REQUIRES_REVIEW',
    'GRATUITY_CONTRACT_CONTINUITY_REQUIRES_EVIDENCE',
    'CAP_APPLIED',
})


def reject(code, message, status=409):
    raise HTTPException(status_code=status, detail={'code': code, 'message': message})


def snapshot_hash(settlement):
    # Bind also to review generation, since identical recalculation must be re-reviewed.
    if settlement.reviewed_at is None:
        reject('GRATUITY_REVIEW_REQUIRED', 'Submit FnF for review first.')
    data={'company_id':str(settlement.company_id),'employee_id':str(settlement.employee_id),
          'settlement_id':str(settlement.id),'reviewed_at':settlement.reviewed_at.astimezone(UTC).isoformat(),
          'breakup':settlement.settlement_breakup}
    return hashlib.sha256(json.dumps(data,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def validate_attestation(breakup, *, approved_amount_paise, verified_wage_paise, evidence):
    review=breakup.get('gratuity_validation')
    if not isinstance(review,dict): reject('GRATUITY_RECALCULATE_REQUIRED','Current gratuity calculation is required.')
    reasons=review.get('reason_codes')
    if not isinstance(reasons,list) or any(not isinstance(x,str) for x in reasons):
        reject('GRATUITY_RECALCULATE_REQUIRED','Current reason codes are required.')
    if review.get('eligible_estimate') is not True:
        code='INELIGIBLE_TENURE' if 'INELIGIBLE_TENURE' in reasons else 'MISSING_BASIC_DA' if 'MISSING_BASIC_DA' in reasons else 'GRATUITY_ENTITLEMENT_UNVERIFIED'
        reject(code,'Entitlement verification failed.')
    basic,da=review.get('basic_paise'),review.get('da_paise')
    if type(basic) is not int or type(da) is not int or basic<0 or da<0 or basic+da<=0:
        reject('MISSING_BASIC_DA','Exact last-drawn basic and DA are required.')
    cap=review.get('statutory_cap_paise'); uncapped=review.get('uncapped_amount_paise'); amount=review.get('amount_paise')
    if (type(cap) is not int or cap!=exact_paise(STATUTORY_CAP_2026,'statutory cap')
            or review.get('configured_policy_cap_paise')!=cap):
        reject('GRATUITY_CAP_CONFIGURATION_REVIEW_REQUIRED','Effective company policy must match verified statutory ceiling; enhanced benefit requires separate review.')
    if (type(amount) is not int or type(uncapped) is not int or not 0<amount<=cap
            or uncapped>2**63-1 or amount!=min(uncapped,cap) or amount!=breakup.get('gratuity_paise')
            or type(approved_amount_paise) is not int or amount!=approved_amount_paise):
        reject('GRATUITY_AMOUNT_MISMATCH','Approval amount differs from canonical capped entitlement.')
    if (type(verified_wage_paise) is not int or verified_wage_paise!=review.get('wage_basis_paise')
            or verified_wage_paise<basic+da):
        reject('GRATUITY_WAGE_RECALCULATION_REQUIRED','Verified statutory wages differ from calculation; recalculate, do not underpay.')
    unresolved=set(reasons)-ATTESTABLE
    if unresolved:
        reject('GRATUITY_UNRESOLVED_ENTITLEMENT','Resolve '+', '.join(sorted(unresolved))+' before authorization.')
    required={'service_ref','wage_ref','policy_ref'}
    if 'GRATUITY_EXCEPTION_EVENT_REQUIRES_EVIDENCE' in reasons:
        required.add('event_ref')
        if not breakup.get('exit_id'): reject('GRATUITY_EXIT_EVIDENCE_REQUIRED','Exception requires a linked exit.')
    if 'GRATUITY_CONTRACT_CONTINUITY_REQUIRES_EVIDENCE' in reasons:
        required.add('event_ref')
    if 'GRATUITY_BENEFICIARY_REVIEW_REQUIRED' in reasons: required.add('beneficiary_ref')
    if not isinstance(evidence,dict) or evidence.get('attested') is not True:
        reject('GRATUITY_ATTESTATION_REQUIRED','Explicit reviewer attestation required.',422)
    for key in required:
        value=evidence.get(key)
        if not isinstance(value,str) or re.fullmatch(r'[A-Za-z0-9._:/-]{1,160}',value) is None:
            reject('GRATUITY_EVIDENCE_REQUIRED','Missing or invalid '+key+'. Supply document reference only.',422)
    return {k:evidence[k] for k in sorted(required)} | {'attested':True}


async def current_authorization(session, settlement):
    if not getattr(settlement,'reviewed_at',None): return None
    row=await session.scalar(select(Authorization).where(
        Authorization.company_id==settlement.company_id,Authorization.employee_id==settlement.employee_id,
        Authorization.settlement_id==settlement.id,Authorization.reviewed_at==settlement.reviewed_at))
    if row is None or row.snapshot_hash!=snapshot_hash(settlement): return None
    try:
        validate_attestation(settlement.settlement_breakup, approved_amount_paise=row.amount_paise,
                             verified_wage_paise=row.wage_paise,evidence=row.evidence)
    except HTTPException: return None
    review=settlement.settlement_breakup['gratuity_validation']
    if row.uncapped_amount_paise!=review['uncapped_amount_paise'] or row.statutory_cap_paise!=review['statutory_cap_paise']:
        return None
    return row


async def authorize(session, *, company_id, settlement_id, actor_id, approved_amount_paise, verified_wage_paise, evidence):
    from app.services.payroll.full_and_final_service import FullAndFinalService as F
    from app.services.payroll.salary_ownership_service import SalaryOwnershipService
    from sqlalchemy import text
    try:
        F._require_actor(actor_id)
        if not isinstance(company_id,UUID) or not company_id.int:
            reject('TENANT_REQUIRED','Organization context required.',403)
        if session.get_bind().dialect.name != "postgresql" or not await session.scalar(
            text("SELECT to_regclass('fnf_gratuity_authorizations')").execution_options(tenant_safe=True)
        ):
            reject('GRATUITY_AUTHORIZATION_SCHEMA_REQUIRED','Authorization schema unavailable.',503)
        settlement=await F.get_settlement(session,settlement_id,company_id=company_id,lock=True)
        user=await session.scalar(select(User).where(User.id==actor_id, User.company_id==company_id,
            User.is_active.is_(True),User.is_verified.is_(True),User.is_deleted.is_(False),User.account_status=='ACTIVE').with_for_update())
        role=getattr(getattr(user,'role',None),'value',None)
        if user is None or role not in REVIEWER_ROLES:
            reject('GRATUITY_FINANCE_APPROVER_REQUIRED','Active organization finance approver required.',403)
        employee=await session.scalar(select(Employee).where(Employee.id==settlement.employee_id,
            Employee.company_id==company_id,Employee.is_deleted.is_(False)))
        if employee is None: reject('GRATUITY_EMPLOYEE_REQUIRED','Settlement employee unavailable.')
        if actor_id in {settlement.created_by,settlement.processed_by,settlement.reviewed_by,employee.user_id}:
            reject('MAKER_CHECKER_VIOLATION','Independent finance approver required.',403)
        if settlement.status not in {'UNDER_REVIEW','PENDING_APPROVAL'} or not settlement.reviewed_at or settlement.paid_amount_paise:
            reject('GRATUITY_REVIEW_REQUIRED','Only current unpaid FnF under review can be authorized.')
        # Prevent duplicate gratuity payout across multiple settlements on the same employee/exit.
        from app.models.payroll_models import FullAndFinalSettlement
        dup_paid = (await session.execute(select(FullAndFinalSettlement).where(
            FullAndFinalSettlement.company_id == company_id,
            FullAndFinalSettlement.employee_id == employee.id,
            FullAndFinalSettlement.id != settlement.id,
            FullAndFinalSettlement.status.in_(('PAID', 'SETTLED', 'FINALIZED', 'PAYMENT_PENDING')),
        ))).scalars().all()
        for other_fnf in dup_paid:
            other_br = other_fnf.settlement_breakup if isinstance(other_fnf.settlement_breakup, dict) else {}
            if int(other_br.get('gratuity_paise') or 0) > 0:
                reject('GRATUITY_DUPLICATE_DISBURSEMENT_BLOCKED', 'Another active or settled FnF already authorizes gratuity for this employee.')
        await SalaryOwnershipService.acquire(session,company_id=company_id,start=settlement.last_working_date,end=settlement.last_working_date)
        await F._assert_current_snapshot(session,settlement)
        br=F._validate_snapshot(settlement)
        refs=validate_attestation(br,approved_amount_paise=approved_amount_paise,verified_wage_paise=verified_wage_paise,evidence=evidence)
        row=await current_authorization(session,settlement)
        repeated = row is not None
        if row is not None:
            if row.actor_id!=actor_id or row.evidence!=refs:
                reject('GRATUITY_ALREADY_AUTHORIZED','Current review already authorized; submit a new review to correct it.')
        else:
            existing=await session.scalar(select(Authorization.id).where(Authorization.company_id==company_id,
                Authorization.settlement_id==settlement.id,Authorization.reviewed_at==settlement.reviewed_at))
            if existing is not None: reject('GRATUITY_STALE_AUTHORIZATION','Recalculate and submit a new review.')
            review=br['gratuity_validation']
            row=Authorization(company_id=company_id,employee_id=employee.id,settlement_id=settlement.id,
                actor_id=actor_id,actor_role=role,reviewed_at=settlement.reviewed_at,snapshot_hash=snapshot_hash(settlement),
                wage_paise=verified_wage_paise,amount_paise=approved_amount_paise,uncapped_amount_paise=review['uncapped_amount_paise'],
                statutory_cap_paise=review['statutory_cap_paise'],evidence=refs)
            session.add(row)
            await session.flush() # strict audit record, failure must abort the authorization
            await session.refresh(row)
        result={'authorization_id':str(row.id),'entitlement_authorized':True,'before_authorized_paise':row.amount_paise if repeated else 0,'already_authorized':repeated,
                'after_authorized_paise':row.amount_paise,'uncapped_amount_paise':row.uncapped_amount_paise,
                'statutory_cap_paise':row.statutory_cap_paise,'actor_id':str(row.actor_id),
                'reviewed_at':row.reviewed_at.isoformat(),'created_at':row.created_at.isoformat(),
                'snapshot_hash':row.snapshot_hash,'bank_payment_authorized':False}
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        raise
