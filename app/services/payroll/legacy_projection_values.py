"""Exact, non-authoritative projection of canonical FnF amounts to legacy fields."""
from decimal import Decimal, InvalidOperation


def amounts(breakup):
    def read(key, display=None):
        if key in breakup:
            value=breakup[key]
            if type(value) is not int:
                raise ValueError(f'{key} must be exact integer paise')
            return Decimal(value)/Decimal(100)
        value=breakup.get(display,0) if display else 0
        if value is None:
            value=0
        if isinstance(value,bool):
            raise ValueError(f'{display} invalid money value')
        try:
            value=Decimal(str(value))
            if not value.is_finite() or value != value.quantize(Decimal('.01')):
                raise ValueError(f'{display} invalid money precision')
            return value
        except InvalidOperation as exc:
            raise ValueError(f'{display} invalid money value') from exc

    def aggregate(keys, display):
        # Older snapshots can carry a display aggregate but no exact breakdown.
        if all(key in breakup for key in keys):
            return sum((read(key) for key in keys),Decimal(0))
        return read('__absent__',display)

    loan = read('total_loan_recovery_paise','loan_recovery')
    # Historical loan_recovery display is an aggregate in the existing API.
    # The advance is already included; never count it again as other deduction.
    other = sum((read(key+'_paise',key) for key in
        ('statutory_pf','statutory_esi','professional_tax','tds','other_deductions')), Decimal(0))
    return {
        'last_salary':read('last_salary_paise','last_salary'),
        'pending_salary':aggregate(('pending_salary_paise','prorated_salary_paise','arrears_paise'),'pending_salary'),
        'leave_encashment':read('leave_encashment_paise','leave_encashment'),
        'gratuity':read('gratuity_paise','gratuity'), 'bonus':read('bonus_paise','bonus'),
        'incentives':aggregate(('incentives_paise','notice_payout_paise'),'incentives'),
        'recoveries':Decimal('0.00'),  # aggregate not repeated in individual deductions
        'notice_recovery':read('notice_recovery_paise','notice_recovery'),
        'asset_recovery':read('asset_recovery_paise','asset_recovery'),
        'loan_recovery':loan, 'other_deductions':other,
    }
