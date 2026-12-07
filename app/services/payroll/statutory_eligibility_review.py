"""Review-only evidence gate; does not change payroll or authorize deductions.

Inputs must be populated by a tenant-scoped trusted repository and verified by
statutory compliance. Do not accept this object directly from an API client.
No database model, consent endpoint, or production invocation is provided here.
"""
from dataclasses import dataclass
from datetime import date
from typing import Optional


@dataclass(frozen=True)
class AuthorizationEvidence:
    company_id: str
    employee_id: str
    scheme: str  # EPF or EPS; never interchangeable
    employee_consent_ref: str
    employer_consent_ref: str
    authority_approval_ref: str
    effective_from: date
    effective_to: Optional[date] = None
    revoked_on: Optional[date] = None

    def valid_for(self, company_id: str, employee_id: str, scheme: str, on_date: date) -> bool:
        return (self.company_id == company_id and self.employee_id == employee_id
                and self.scheme == scheme and all(isinstance(v,str) and bool(v.strip()) for v in (
                    self.employee_consent_ref,self.employer_consent_ref,self.authority_approval_ref))
                and self.effective_from <= on_date
                and (self.effective_to is None or on_date <= self.effective_to)
                and (self.revoked_on is None or on_date < self.revoked_on))


def review_membership(*, company_id: str, employee_id: str, on_date: date,
                      joining_wage_paise: int, wage_ceiling_paise: int,
                      current_wage_paise: int, prior_pf_membership_continues: Optional[bool],
                      prior_eps_membership_continues: Optional[bool], age: Optional[int],
                      establishment_covered: Optional[bool], form11_ref: Optional[str],
                      international_worker: Optional[bool], opt_out_requested: bool=False,
                      higher_pf_requested: bool=False, higher_eps_requested: bool=False,
                      epf_authorization: Optional[AuthorizationEvidence]=None,
                      eps_authorization: Optional[AuthorizationEvidence]=None) -> dict:
    """Return proposed ordinary domestic membership and unresolved evidence.

    Special cases (including international workers and pension exceptions) are
    intentionally not decided automatically. Joining ceiling must be the one
    applicable at the verified membership event, not the current wage ceiling.
    """
    for amount in (joining_wage_paise,wage_ceiling_paise,current_wage_paise):
        if type(amount) is not int or amount < 0:
            raise ValueError('Nonnegative integer paise required')
    issues=[]
    if not company_id or not employee_id or type(on_date) is not date or wage_ceiling_paise == 0:
        raise ValueError('Tenant, employee, effective date and positive ceiling required')
    if not form11_ref or not form11_ref.strip(): issues.append('MEMBERSHIP_DECLARATION_MISSING')
    if establishment_covered is None: issues.append('ESTABLISHMENT_COVERAGE_UNKNOWN')
    if prior_pf_membership_continues is None or prior_eps_membership_continues is None: issues.append('PRIOR_MEMBERSHIP_UNKNOWN')
    if age is None: issues.append('AGE_UNKNOWN')
    elif type(age) is not int or age < 0: raise ValueError('Invalid age')
    if international_worker is not False: issues.append('INTERNATIONAL_WORKER_LEGAL_REVIEW')
    epf_valid=epf_authorization is not None and epf_authorization.valid_for(company_id,employee_id,'EPF',on_date)
    eps_valid=eps_authorization is not None and eps_authorization.valid_for(company_id,employee_id,'EPS',on_date)
    if higher_pf_requested and not epf_valid: issues.append('EPF_HIGHER_WAGE_AUTHORIZATION_REQUIRED')
    if higher_eps_requested and not eps_valid: issues.append('EPS_HIGHER_WAGE_AUTHORIZATION_REQUIRED')
    epf=eps=None
    if establishment_covered is True and international_worker is False and prior_pf_membership_continues is not None:
        epf=prior_pf_membership_continues or joining_wage_paise <= wage_ceiling_paise or epf_valid
        if opt_out_requested and epf: issues.append('MANDATORY_PF_OPT_OUT_REJECTED')
        if age is not None and prior_eps_membership_continues is not None:
            eps=bool(epf and age < 58 and (prior_eps_membership_continues or joining_wage_paise <= wage_ceiling_paise))
    elif establishment_covered is False:
        issues.append('NON_COVERED_ESTABLISHMENT_REVIEW')
    return {'proposed_epf':epf,'proposed_eps':eps,'higher_pf_evidence_present':bool(epf_valid),
            'higher_eps_evidence_present':bool(eps_valid),'issues':issues,
            'review_required':True,'payroll_authorized':False}
