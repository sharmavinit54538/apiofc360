"""Comprehensive verification tests for Tasks 05-10 (Gratuity, Form 11, IW, Higher Pension, ESI, TDS)."""

from datetime import date, datetime, UTC
from decimal import Decimal
import uuid
import pytest

from app.models.statutory_pf_profiles import (
    EmployeeForm11Declaration,
    EmployeeInternationalWorkerProfile,
    PfHigherWageAuthorization,
)
from app.services.payroll.fnf_gratuity_values import (
    calculate_gratuity_interest_and_deadline,
    calculate_gratuity_tax_breakdown,
    gratuity_review,
    service_years,
)
from app.services.payroll.pf_eligibility_service import (
    evaluate_form11_membership,
    evaluate_higher_pension_authorizations,
    evaluate_international_worker_pf,
    historical_pf_ceiling_paise,
)
from app.services.payroll.statutory_service import StatutoryService as S


def test_task05_gratuity_240_190_days_seasonal_forfeiture_interest_and_tax():
    # 4 years + 240 worked days qualifies as 5 completed years under Sec 2A
    assert service_years(date(2021, 1, 1), date(2025, 9, 10), worked_days_in_final_year=240) == (5, False)
    assert service_years(date(2021, 1, 1), date(2025, 7, 15), worked_days_in_final_year=190, is_five_day_week=True) == (5, False)
    assert service_years(date(2021, 1, 1), date(2025, 7, 15), worked_days_in_final_year=180, is_five_day_week=True) == (4, True)

    # Seasonal establishment uses 7 days per season
    seasonal = gratuity_review(
        Decimal("26000"), Decimal("0"), date(2019, 1, 1), date(2026, 3, 1),
        policy_cap="2000000", statutory_wage="26000", is_seasonal=True, seasons_worked=8,
    )
    assert seasonal["amount_paise"] == 5_600_000  # 26000 * 7 * 8 / 26 = Rs 56,000

    # Forfeiture: partial damage deduction vs full misconduct forfeiture
    partial = gratuity_review(
        Decimal("52000"), Decimal("0"), date(2020, 1, 1), date(2026, 1, 1),
        policy_cap="2000000", statutory_wage="52000",
        dismissal_forfeiture_ground="WILLFUL_OMISSION_DAMAGE", damage_caused_paise=5_000_000,
    )
    assert partial["forfeited_paise"] == 5_000_000
    assert partial["amount_paise"] == 13_000_000  # 1,80,000 - 50,000

    full_forf = gratuity_review(
        Decimal("52000"), Decimal("0"), date(2020, 1, 1), date(2026, 1, 1),
        policy_cap="2000000", statutory_wage="52000",
        dismissal_forfeiture_ground="RIOTOUS_VIOLENT_CONDUCT",
    )
    assert (full_forf["forfeited_paise"], full_forf["amount_paise"]) == (18_000_000, 0)

    # Sec 7(3A) 30-day due date + 10% p.a. simple interest
    dl = calculate_gratuity_interest_and_deadline(18_000_000, date(2026, 1, 1), actual_payment_date=date(2026, 5, 1))
    assert dl["payment_due_date"] == date(2026, 1, 31)
    assert dl["overdue_days"] == 90
    assert dl["interest_due_paise"] == 443_836

    # Sec 10(10) tax exempt vs taxable enhanced gratuity
    tax_split = calculate_gratuity_tax_breakdown(
        250_000_000, last_drawn_monthly_wage_paise=5_200_000, completed_years_service=6, prior_exempt_gratuity_paise=0,
    )
    assert tax_split["exempt_gratuity_paise"] == 18_000_000
    assert tax_split["taxable_gratuity_paise"] == 232_000_000


def test_task06_pf_form11_historical_ceilings_and_membership_continuity():
    assert historical_pf_ceiling_paise(date(2013, 5, 1)) == 650_000
    assert historical_pf_ceiling_paise(date(2020, 1, 1)) == 1_500_000
    assert historical_pf_ceiling_paise(date(2026, 9, 17)) == 2_500_000

    # Prior EPF member (joining 2013 with salary 18k) continues PF despite wages > threshold; pending/rejected blocked
    f11_verified = EmployeeForm11Declaration(
        company_id=uuid.uuid4(), employee_id=uuid.uuid4(), declaration_date=date(2025, 1, 1),
        previous_epf_member=True, previous_eps_member=False, previous_uan="101234567890",
        joining_date=date(2025, 1, 1), joining_wages_paise=4_000_000, verification_status="VERIFIED",
    )
    pf_res = S.calculate_pf(basic_paise=4_000_000, form11=f11_verified, as_of_date=date(2026, 10, 1), uan_number="101234567890")
    assert pf_res["is_active"] is True
    assert pf_res["eps_membership_active"] is False  # First joined EPS post-2014 above Rs 15k -> EPF yes, EPS no

    f11_pending = EmployeeForm11Declaration(
        company_id=uuid.uuid4(), employee_id=uuid.uuid4(), declaration_date=date(2025, 1, 1),
        previous_epf_member=True, verification_status="PENDING",
    )
    with pytest.raises(ValueError, match="Form 11"):
        S.calculate_pf(basic_paise=2_000_000, form11=f11_pending, require_form11_validation=True)


def test_task07_international_worker_ssa_coc_and_judicial_review():
    # Unreviewed IW without CoC fails strict clearance
    with pytest.raises(ValueError, match="IW_PROFILE_AND_COC_MISSING"):
        S.calculate_pf(basic_paise=5_000_000, is_international_worker=True, require_iw_clearance=True)

    # Active valid German CoC grants exemption on EPF & EPS
    iw_de = EmployeeInternationalWorkerProfile(
        company_id=uuid.uuid4(), employee_id=uuid.uuid4(),
        nationality="DE", passport_country="DE", ssa_country_code="DE",
        has_certificate_of_coverage=True, coc_number="DE-COC-9988",
        coc_valid_from=date(2026, 1, 1), coc_valid_to=date(2027, 12, 31),
        exemption_scope="EXEMPT_EPF_AND_EPS", legal_review_status="APPROVED",
    )
    coc_pf = S.calculate_pf(
        basic_paise=5_000_000, is_international_worker=True, iw_profile=iw_de,
        as_of_date=date(2026, 10, 1), require_iw_clearance=True,
    )
    assert coc_pf["is_active"] is False and coc_pf["iw_coc_exempt"] is True

    # Expired CoC blocks clearance
    iw_exp = EmployeeInternationalWorkerProfile(
        company_id=uuid.uuid4(), employee_id=uuid.uuid4(),
        nationality="DE", passport_country="DE", ssa_country_code="DE",
        has_certificate_of_coverage=True, coc_number="DE-COC-OLD",
        coc_valid_from=date(2024, 1, 1), coc_valid_to=date(2025, 12, 31),
        exemption_scope="EXEMPT_EPF_AND_EPS", legal_review_status="APPROVED",
    )
    with pytest.raises(ValueError, match="IW_COC_EXPIRED_FOR_PERIOD"):
        S.calculate_pf(
            basic_paise=5_000_000, is_international_worker=True, iw_profile=iw_exp,
            as_of_date=date(2026, 10, 1), require_iw_clearance=True,
        )

    # Approved IW without CoC contributes on full wages (Para 83, Delhi HC SpiceJet 2025-11-04 notice attached)
    iw_no_coc = EmployeeInternationalWorkerProfile(
        company_id=uuid.uuid4(), employee_id=uuid.uuid4(),
        nationality="US", passport_country="US", has_certificate_of_coverage=False,
        legal_review_status="APPROVED",
    )
    iw_res = S.calculate_pf(
        basic_paise=5_000_000, is_international_worker=True, iw_profile=iw_no_coc,
        as_of_date=date(2026, 10, 1), require_iw_clearance=True,
    )
    assert iw_res["pf_wage_paise"] == 5_000_000
    assert "SpiceJet" in iw_res["iw_judicial_notice"]


def test_task08_higher_pension_requires_epfo_joint_option_and_diversion():
    # Employee checkbox without EPFO approval must block when authorization enforcement is active
    with pytest.raises(ValueError, match="HIGHER_PENSION_EPFO_APPROVAL_MISSING"):
        S.calculate_pf(
            basic_paise=4_000_000, pf_higher_wage_opted=True, eps_higher_wage_opted=True,
            higher_wage_authorizations=[], require_higher_pension_approval=True,
            as_of_date=date(2026, 10, 1),
        )

    auth = PfHigherWageAuthorization(
        company_id=uuid.uuid4(), employee_id=uuid.uuid4(), authorization_type="EPF_AND_EPS",
        employee_consent_ref="EMP-CONSENT-1", employer_auth_ref="EMPR-AUTH-1",
        epfo_joint_option_ref="EPFO-JO-2025-100", epfo_approval_status="EPFO_APPROVED",
        effective_from=date(2025, 1, 1), effective_to=date(2027, 12, 31),
        is_pre_2014_continuous_member=True, additional_eps_1_16_pct_applicable=True,
    )
    res = S.calculate_pf(
        basic_paise=4_000_000, pf_higher_wage_opted=True, eps_higher_wage_opted=True,
        higher_wage_authorizations=[auth], require_higher_pension_approval=True,
        as_of_date=date(2026, 10, 1),
    )
    assert res["eps_wage_paise"] == 4_000_000
    # 8.33% of 40,000 = 333200 + 1.16% of (40,000 - 25,000 = 15,000 = 17400) => 350600
    assert res["employer_eps_additional_1_16_paise"] == 17_400
    assert res["employer_eps_paise"] == 333_200 + 17_400


def test_task09_complex_esi_daily_piece_and_missing_wage_basis():
    daily_exempt = S.calculate_esi(
        gross_monthly_paise=440_000, wage_basis="DAILY_RATED", daily_rate_paise=17_600,
        as_of_date=date(2026, 11, 25),
    )
    assert (daily_exempt["employee_esi_paise"], daily_exempt["employee_share_exempt"]) == (0, True)
    assert daily_exempt["employer_esi_paise"] > 0

    piece_exempt = S.calculate_esi(
        gross_monthly_paise=350_000, wage_basis="PIECE_RATED", piece_rate_wages_paise=350_000, worked_days=20,
        as_of_date=date(2026, 11, 25),
    )
    assert (piece_exempt["computed_daily_average_paise"], piece_exempt["employee_esi_paise"]) == (17_500, 0)

    with pytest.raises(ValueError, match="ESI wage basis missing"):
        S.calculate_esi(
            gross_monthly_paise=1_000_000, wage_basis="PIECE_RATED", worked_days=0,
            as_of_date=date(2026, 11, 25), raise_on_missing_wage_basis=True,
        )


def test_task10_tds_nri_senior_surcharge_marginal_relief_and_nps():
    # Non-resident gets zero 87A rebate even at Rs 7L New Regime
    nri = S.calculate_tds(77_500_000, "NEW", financial_year="2024-2025", residency_status="NON_RESIDENT")
    assert nri["rebate_87a_paise"] == 0
    assert nri["annual_tax_paise"] > 0

    # Super-senior >=80 Old Regime has Rs 5L basic exemption (Rs 5.5L minus Rs 50k std = 5L -> 0 tax)
    super_sr = S.calculate_tds(55_000_000, "OLD", financial_year="2025-2026", residency_status="RESIDENT", age=82)
    assert (super_sr["taxpayer_age_category"], super_sr["annual_tax_paise"]) == ("SUPER_SENIOR", 0)

    # Surcharge marginal relief above Rs 50,00,000 taxable (e.g. gross 51,75,000 - 75,000 std = 51,00,000)
    high = S.calculate_tds(517_500_000, "NEW", financial_year="2026-2027")
    assert high["surcharge_marginal_relief_paise"] > 0
    assert "ITA 2025" in high["assessment_year"]

    # Employer NPS 80CCD(2) capped at 14% under New Regime (FY 2026-27) and 10% Old private sector
    new_nps = S.calculate_tds(
        200_000_000, "NEW", financial_year="2026-2027", basic_annual_paise=100_000_000,
        declarations={"section_80ccd2": 200_000},  # declared 2L, capped at 14% of 10L = 1.4L
    )
    assert new_nps["taxable_income_paise"] == 200_000_000 - 7_500_000 - 14_000_000
