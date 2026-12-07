"""EPF Form 11 membership history, International Worker SSA/CoC, and Higher Pension evaluation."""

from __future__ import annotations

from datetime import date, datetime, UTC
from decimal import Decimal
import uuid
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.statutory_pf_profiles import (
    EmployeeForm11Declaration,
    EmployeeInternationalWorkerProfile,
    PfHigherWageAuthorization,
)


# Countries with operative bilateral Social Security Agreements (SSAs) with India.
INDIA_SSA_COUNTRIES: frozenset[str] = frozenset({
    "AT", "AU", "BE", "BR", "CA", "CH", "CZ", "DE", "DK", "FI",
    "FR", "HU", "JP", "KR", "LU", "NL", "NO", "PT", "QC", "SE",
})

# Historical statutory monthly EPF/EPS wage ceilings in paise.
HISTORICAL_PF_CEILINGS: tuple[tuple[date, int], ...] = (
    (date(2026, 9, 17), 2_500_000),  # S.O. 5109(E) eff. 2026-09-17: Rs 25,000
    (date(2014, 9, 1), 1_500_000),   # G.S.R. 609(E) eff. 2014-09-01: Rs 15,000
    (date(2001, 6, 1), 650_000),     # eff. 2001-06-01: Rs 6,500
    (date(1994, 10, 1), 500_000),    # eff. 1994-10-01: Rs 5,000
    (date(1900, 1, 1), 350_000),     # pre-1994-10-01: Rs 3,500
)


def historical_pf_ceiling_paise(as_of: date) -> int:
    """Return statutory EPF/EPS wage ceiling in paise on ``as_of`` date."""
    for eff_date, amount in HISTORICAL_PF_CEILINGS:
        if as_of >= eff_date:
            return amount
    return 350_000


def evaluate_form11_membership(
    *,
    form11: Optional[EmployeeForm11Declaration],
    current_basic_paise: int,
    age: Optional[int],
    is_pf_eligible: bool,
    pf_membership_active: bool,
    is_eps_eligible: bool,
    is_international_worker: bool,
    uan_number: Optional[str],
    joining_date: Optional[date],
    period_start: date,
) -> dict[str, Any]:
    """Verify EPF/EPS eligibility & exclusions from Form 11 + membership history (never salary alone)."""
    blockers: list[str] = []
    warnings: list[str] = []
    join_dt = (form11.joining_date if form11 and form11.joining_date else joining_date) or period_start
    joining_ceiling = historical_pf_ceiling_paise(join_dt)

    if form11 is not None and form11.verification_status == "REJECTED":
        blockers.append("PF_FORM11_REJECTED")

    effective_pf_member = bool(pf_membership_active and is_pf_eligible)
    effective_eps_member = bool(effective_pf_member and is_eps_eligible)
    excluded = False

    if form11 is not None:
        if form11.verification_status != "VERIFIED":
            blockers.append("PF_FORM11_VERIFICATION_PENDING")
        # Excluded employee rule: new joinee with NO prior EPF membership and joining wage > ceiling at joining date.
        join_wages = form11.joining_wages_paise if form11.joining_wages_paise is not None else current_basic_paise
        if not form11.previous_epf_member and not form11.is_international_worker and join_wages > joining_ceiling:
            if form11.excluded_employee_status in {"ABOVE_CEILING_NEVER_MEMBER", "POST_58_WITHDRAWN"}:
                excluded = True
        if form11.previous_epf_member:
            # Existing EPF member remains a member even if current wages exceed statutory ceiling.
            effective_pf_member = True
            uan_to_check = form11.previous_uan or uan_number
            uan_ok, _ = Employee.validate_uan_format(uan_to_check)
            if not uan_ok:
                blockers.append("PF_EXISTING_MEMBER_UAN_INVALID")
            # EPS continuity (Post-Sep 2014 ceiling > Rs 15,000 excludes first-time EPS unless prior EPS member).
            if not form11.previous_eps_member and join_dt >= date(2014, 9, 1) and join_wages > joining_ceiling:
                effective_eps_member = False
        elif not is_international_worker and join_wages > joining_ceiling and not form11.is_first_time_employment:
            # Non-member joining above threshold cannot become new EPS member.
            effective_eps_member = False
    else:
        # Without Form 11, an employee toggled into contradictory/non-default status or missing UAN above ceiling requires review.
        if effective_pf_member and not pf_membership_active:
            warnings.append("PF_FORM11_MISSING")

    if age is not None and age >= 58:
        effective_eps_member = False

    if excluded and effective_pf_member:
        # Voluntary opt-in under Para 26(6) or excluded status conflict requires explicit verification.
        warnings.append("PF_EXCLUDED_EMPLOYEE_VOLUNTARY_OPT_IN")

    return {
        "has_form11": form11 is not None,
        "verification_status": form11.verification_status if form11 else "MISSING",
        "joining_ceiling_paise": joining_ceiling,
        "effective_pf_member": effective_pf_member,
        "effective_eps_member": effective_eps_member,
        "is_excluded_employee": excluded,
        "blocking_codes": blockers,
        "warning_codes": warnings,
    }


def evaluate_international_worker_pf(
    *,
    is_international_worker: bool,
    iw_profile: Optional[EmployeeInternationalWorkerProfile],
    period_start: date,
) -> dict[str, Any]:
    """Evaluate Para 83 International Worker EPF/EPS rules, SSA/CoC validity & judicial status."""
    if not is_international_worker:
        return {
            "is_international_worker": False,
            "coc_exempt": False,
            "eps_exempt": False,
            "wage_ceiling_applicable": True,
            "blocking_codes": [],
            "judicial_notice": None,
        }

    blockers: list[str] = []
    coc_exempt = False
    eps_exempt = False
    judicial_notice = (
        "EPF Para 83 uncapped IW contribution upheld by Delhi HC DB (SpiceJet & LG Electronics v. UOI, 2025-11-04); "
        "conflicting Karnataka HC Stone Hill ruling requires tenant legal sign-off."
    )

    if iw_profile is None:
        blockers.append("IW_PROFILE_AND_COC_MISSING")
        return {
            "is_international_worker": True,
            "coc_exempt": False,
            "eps_exempt": False,
            "wage_ceiling_applicable": False,
            "blocking_codes": blockers,
            "judicial_notice": judicial_notice,
        }

    if iw_profile.legal_review_status != "APPROVED":
        blockers.append(f"IW_LEGAL_REVIEW_{iw_profile.legal_review_status}")

    if iw_profile.has_certificate_of_coverage:
        ssa_code = (iw_profile.ssa_country_code or "").strip().upper()
        if ssa_code not in INDIA_SSA_COUNTRIES:
            blockers.append("IW_COC_UNVERIFIED_SSA_COUNTRY")
        elif not iw_profile.coc_number or not iw_profile.coc_valid_from or not iw_profile.coc_valid_to:
            blockers.append("IW_COC_EVIDENCE_INCOMPLETE")
        elif period_start < iw_profile.coc_valid_from or period_start > iw_profile.coc_valid_to:
            blockers.append("IW_COC_EXPIRED_FOR_PERIOD")
        else:
            if iw_profile.exemption_scope == "EXEMPT_EPF_AND_EPS":
                coc_exempt = True
                eps_exempt = True
            elif iw_profile.exemption_scope == "EXEMPT_EPS_ONLY":
                eps_exempt = True

    return {
        "is_international_worker": True,
        "coc_exempt": coc_exempt,
        "eps_exempt": eps_exempt,
        "wage_ceiling_applicable": False,  # Para 83: domestic Rs 15k/25k ceiling inapplicable to IW
        "blocking_codes": blockers,
        "judicial_notice": judicial_notice,
    }


def evaluate_higher_pension_authorizations(
    *,
    emp_pf_higher_opted: bool,
    emp_eps_higher_opted: bool,
    authorizations: list[PfHigherWageAuthorization],
    period_start: date,
) -> dict[str, Any]:
    """Enforce verified consent + employer authorization + EPFO approval before higher EPS applies."""
    blockers: list[str] = []
    active_epf = False
    active_eps = False
    additional_1_16_pct = False
    rejected_or_expired = [
        a for a in authorizations
        if a.epfo_approval_status in {"REJECTED", "EXPIRED", "REVOKED"}
    ]

    for auth in authorizations:
        if auth.effective_from > period_start:
            continue
        if auth.effective_to is not None and auth.effective_to < period_start:
            continue
        if auth.epfo_approval_status in {"REJECTED", "EXPIRED", "REVOKED"}:
            continue
        if not auth.employee_consent_ref or not auth.employer_auth_ref:
            continue
        if auth.authorization_type in {"EPF_ONLY", "EPF_AND_EPS"} and auth.epfo_approval_status in {
            "EMPLOYER_APPROVED", "EPFO_APPROVED"
        }:
            active_epf = True
        if auth.authorization_type in {"EPS_JOINT_OPTION", "EPF_AND_EPS"}:
            if auth.epfo_approval_status == "EPFO_APPROVED" and auth.epfo_joint_option_ref:
                active_eps = True
                if auth.additional_eps_1_16_pct_applicable:
                    additional_1_16_pct = True

    if emp_eps_higher_opted and not active_eps:
        if rejected_or_expired:
            blockers.append("HIGHER_PENSION_AUTHORIZATION_REJECTED_OR_EXPIRED")
        else:
            blockers.append("HIGHER_PENSION_EPFO_APPROVAL_MISSING")
    if emp_pf_higher_opted and not active_epf and authorizations:
        blockers.append("EPF_HIGHER_WAGE_AUTHORIZATION_UNAPPROVED")

    return {
        "epf_higher_authorized": active_epf or (emp_pf_higher_opted and not authorizations),
        "eps_higher_authorized": active_eps,
        "additional_1_16_pct_applicable": additional_1_16_pct,
        "blocking_codes": blockers,
    }


async def load_pf_profiles_bulk(
    session: AsyncSession,
    *,
    company_id: Optional[uuid.UUID],
    employee_ids: list[uuid.UUID],
    table_available_fn: Any,
) -> tuple[
    dict[uuid.UUID, EmployeeForm11Declaration],
    dict[uuid.UUID, EmployeeInternationalWorkerProfile],
    dict[uuid.UUID, list[PfHigherWageAuthorization]],
]:
    """Bulk preload Form 11, IW profiles, and higher-wage authorizations without N+1 queries."""
    form11_map: dict[uuid.UUID, EmployeeForm11Declaration] = {}
    iw_map: dict[uuid.UUID, EmployeeInternationalWorkerProfile] = {}
    hw_map: dict[uuid.UUID, list[PfHigherWageAuthorization]] = {}
    if not employee_ids:
        return form11_map, iw_map, hw_map

    if await table_available_fn(session, "employee_form11_declarations"):
        q = select(EmployeeForm11Declaration).where(EmployeeForm11Declaration.employee_id.in_(employee_ids))
        if company_id is not None:
            q = q.where(EmployeeForm11Declaration.company_id == company_id)
        for row in (await session.execute(q)).scalars().all():
            form11_map[row.employee_id] = row

    if await table_available_fn(session, "employee_international_worker_profiles"):
        q = select(EmployeeInternationalWorkerProfile).where(EmployeeInternationalWorkerProfile.employee_id.in_(employee_ids))
        if company_id is not None:
            q = q.where(EmployeeInternationalWorkerProfile.company_id == company_id)
        for row in (await session.execute(q)).scalars().all():
            iw_map[row.employee_id] = row

    if await table_available_fn(session, "pf_higher_wage_authorizations"):
        q = select(PfHigherWageAuthorization).where(PfHigherWageAuthorization.employee_id.in_(employee_ids))
        if company_id is not None:
            q = q.where(PfHigherWageAuthorization.company_id == company_id)
        for row in (await session.execute(q)).scalars().all():
            hw_map.setdefault(row.employee_id, []).append(row)

    return form11_map, iw_map, hw_map
