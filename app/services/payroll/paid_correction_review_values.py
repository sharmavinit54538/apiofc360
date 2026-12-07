"""Read-only paid correction plan. No cash recovery or ledger write is performed."""
from uuid import UUID, uuid5
from app.services.payroll.fnf_remaining_source_evidence import exact_paise


def plan(*, company_id, original_id, employee_id, paid_amount, corrected_amount,
         original_status, immutable, reason, prior_reversal_ids=()):
    if not all(isinstance(v, UUID) and v.int for v in (company_id,original_id,employee_id)):
        raise ValueError('Explicit scoped payment identity required.')
    if original_id in prior_reversal_ids or str(original_id) in prior_reversal_ids:
        raise ValueError('PAID_TRANSACTION_ALREADY_REVERSED')
    if original_status not in {'PAID','VERIFIED'} or immutable is not True:
        raise ValueError('Verified immutable payment required.')
    if not isinstance(reason,str) or not reason.strip() or len(reason)>500:
        raise ValueError('Correction reason required.')
    paid=exact_paise(paid_amount,'original payment')
    corrected=exact_paise(corrected_amount,'corrected obligation')
    if not paid:
        raise ValueError('Original payment must be positive.')
    group=uuid5(company_id,f'paid-correction:{original_id}')
    entries=[dict(entry_type='ORIGINAL_REFERENCE',transaction_id=str(original_id),amount_paise=paid),
             dict(entry_type='PROPOSED_CONTRA',transaction_id=str(uuid5(group,'contra')),amount_paise=-paid)]
    if corrected:
        entries.append(dict(entry_type='PROPOSED_REPOST',transaction_id=str(uuid5(group,'repost')),amount_paise=corrected))
    for item in entries:
        item.update(original_transaction_id=str(original_id),correction_group_id=str(group))
    return dict(company_id=str(company_id),employee_id=str(employee_id),correction_group_id=str(group),reason=reason.strip(),
                entries=entries,accounting_net_paise=sum(x['amount_paise'] for x in entries),
                actual_paid_paise=paid,overpayment_review_paise=max(paid-corrected,0),
                additional_payment_review_paise=max(corrected-paid,0),
                downstream_status='STATUTORY_BANK_GL_PROPAGATION_REQUIRED',posting_authorized=False)
