"""Comprehensive unit tests for All-India Labour Welfare Fund (LWF) across 28 States and 8 UTs."""

from datetime import date
from types import SimpleNamespace

import pytest

from app.services.payroll.lwf_catalog import ALL_INDIA_JURISDICTION_CODES, LWF_CATALOG
from app.services.payroll.statutory_service import StatutoryService as S


NON_APPLICABLE_CODES = (
    "AR", "BR", "HP", "JH", "JK", "LA", "MN", "ML", "MZ",
    "NL", "RJ", "SK", "TR", "UP", "UK", "AN", "LD", "PY",
)


def test_all_36_indian_jurisdictions_registered():
    assert len(ALL_INDIA_JURISDICTION_CODES) == 36
    assert len(set(ALL_INDIA_JURISDICTION_CODES)) == 36
    for code in ALL_INDIA_JURISDICTION_CODES:
        assert code in LWF_CATALOG


@pytest.mark.parametrize("code", NON_APPLICABLE_CODES)
def test_non_applicable_lwf_jurisdictions_return_zero_explicitly(code):
    res = S.calculate_lwf(3_000_000, code, 12, effective_date=date(2026, 12, 1))
    assert res["state_code"] == code
    assert res["jurisdiction_applicable"] is False
    assert res["is_applicable"] is False
    assert res["employee_lwf_paise"] == 0
    assert res["employer_lwf_paise"] == 0


def test_maharashtra_lwf_historical_and_2024_amendment_rates():
    pre_low = S.calculate_lwf(300_000, "MH", 6, effective_date=date(2024, 3, 17))
    assert (pre_low["employee_lwf_paise"], pre_low["employer_lwf_paise"]) == (600, 1800)
    pre_high = S.calculate_lwf(300_001, "MH", 12, effective_date=date(2024, 3, 17))
    assert (pre_high["employee_lwf_paise"], pre_high["employer_lwf_paise"]) == (1200, 3600)

    post_low = S.calculate_lwf(300_000, "MH", 6, effective_date=date(2024, 3, 18))
    assert (post_low["employee_lwf_paise"], post_low["employer_lwf_paise"]) == (2500, 7500)
    post_high = S.calculate_lwf(5_000_000, "MH", 12, effective_date=date(2026, 12, 1))
    assert (post_high["employee_lwf_paise"], post_high["employer_lwf_paise"]) == (2500, 7500)
    assert post_high["return_form"] == "Form A-1 (MLWB Online)"
    assert S.calculate_lwf(5_000_000, "MH", 5, effective_date=date(2026, 5, 1))["employee_lwf_paise"] == 0


@pytest.mark.parametrize(
    ("on_date", "gross_paise", "expected"),
    [
        (date(2023, 6, 1), 3_000_000, (2500, 5000)),
        (date(2024, 6, 1), 3_000_000, (3100, 6200)),
        (date(2025, 6, 1), 3_000_000, (3400, 6800)),
        (date(2026, 6, 1), 3_000_000, (3500, 7000)),
        (date(2026, 6, 1), 1_000_000, (2000, 4000)),  # 0.2% of 10,000 = 20
        (date(2026, 6, 1), 1_025_000, (2100, 4200)),  # 20.50 rounded half-up to 21
    ],
)
def test_haryana_lwf_cpi_caps_and_percentage_rounding(on_date, gross_paise, expected):
    res = S.calculate_lwf(gross_paise, "HR", on_date.month, effective_date=on_date)
    assert (res["employee_lwf_paise"], res["employer_lwf_paise"]) == expected
    assert res["frequency"] == "MONTHLY"


@pytest.mark.parametrize(
    ("state", "month", "on_date", "gross_paise", "expected"),
    [
        ("AP", 12, date(2026, 12, 1), 2_500_000, (3000, 7000)),
        ("AP", 6, date(2026, 6, 1), 2_500_000, (0, 0)),
        ("CG", 6, date(2026, 6, 1), 2_500_000, (1500, 4500)),
        ("DL", 6, date(2026, 6, 1), 2_500_000, (75, 225)),
        ("GA", 6, date(2026, 6, 1), 2_500_000, (6000, 18000)),
        ("GA", 6, date(2014, 6, 1), 2_500_000, (1200, 3600)),
        ("GJ", 6, date(2026, 6, 1), 300_000, (600, 1200)),
        ("GJ", 6, date(2026, 6, 1), 300_001, (1200, 2400)),
        ("MP", 6, date(2024, 6, 1), 2_500_000, (1000, 3000)),
        ("MP", 12, date(2026, 12, 1), 2_500_000, (1000, 5000)),
        ("PB", 5, date(2026, 5, 1), 2_500_000, (500, 2000)),
        ("CH", 5, date(2026, 5, 1), 2_500_000, (500, 2000)),
        ("TN", 12, date(2026, 12, 1), 2_500_000, (2000, 4000)),
        ("TS", 12, date(2026, 12, 1), 2_500_000, (200, 500)),
        ("WB", 6, date(2023, 6, 1), 2_500_000, (300, 1500)),
        ("WB", 6, date(2026, 6, 1), 2_500_000, (300, 3000)),
    ],
)
def test_state_and_ut_lwf_rates_schedules_and_history(state, month, on_date, gross_paise, expected):
    res = S.calculate_lwf(gross_paise, state, month, effective_date=on_date)
    assert (res["employee_lwf_paise"], res["employer_lwf_paise"]) == expected


def test_conditional_lwf_jurisdictions_fail_closed_without_context_and_resolve_with_context():
    for code in ("KL", "AS", "OD", "DH"):
        with pytest.raises(ValueError, match="LWF rules missing"):
            S.calculate_lwf(2_500_000, code, 12, effective_date=date(2026, 12, 1))

    kl_shop = S.calculate_lwf(2_500_000, "KL", 5, effective_date=date(2026, 5, 1), establishment_type="SHOPS_COMMERCIAL")
    assert (kl_shop["employee_lwf_paise"], kl_shop["employer_lwf_paise"], kl_shop["frequency"]) == (5000, 5000, "MONTHLY")

    kl_factory = S.calculate_lwf(2_500_000, "KL", 6, effective_date=date(2026, 6, 1), establishment_type="FACTORY")
    assert (kl_factory["employee_lwf_paise"], kl_factory["employer_lwf_paise"], kl_factory["frequency"]) == (4500, 4500, "SEMI_ANNUAL")

    od_covered = S.calculate_lwf(2_500_000, "OD", 12, effective_date=date(2026, 12, 1), establishment_employee_count=20)
    assert (od_covered["employee_lwf_paise"], od_covered["employer_lwf_paise"]) == (1000, 2000)

    od_small = S.calculate_lwf(2_500_000, "OD", 12, effective_date=date(2026, 12, 1), establishment_employee_count=19)
    assert (od_small["employee_lwf_paise"], od_small["employer_lwf_paise"]) == (0, 0)
    assert od_small["exempt_reason"] == "ESTABLISHMENT_BELOW_20_EMPLOYEES"

    as_comm = S.calculate_lwf(2_500_000, "AS", 12, effective_date=date(2026, 12, 1), establishment_type="COMMERCIAL")
    assert (as_comm["employee_lwf_paise"], as_comm["employer_lwf_paise"], as_comm["is_applicable"]) == (0, 0, False)

    dh_dnh = S.calculate_lwf(2_500_000, "DH", 12, effective_date=date(2026, 12, 1), sub_territory="DNH")
    assert (dh_dnh["employee_lwf_paise"], dh_dnh["employer_lwf_paise"]) == (0, 0)
    dh_dd = S.calculate_lwf(2_500_000, "DH", 12, effective_date=date(2026, 12, 1), sub_territory="DD")
    assert (dh_dd["employee_lwf_paise"], dh_dd["employer_lwf_paise"]) == (6000, 18000)


def test_lwf_exemptions_for_role_apprentice_supervisory_threshold_and_stale_seed():
    apprentice = S.calculate_lwf(2_500_000, "MH", 12, effective_date=date(2026, 12, 1), is_apprentice=True)
    assert (apprentice["employee_lwf_paise"], apprentice["exempt_reason"]) == (0, "APPRENTICE_EXEMPT")

    mgr = S.calculate_lwf(5_000_000, "TN", 12, effective_date=date(2026, 12, 1), employee_category="MANAGERIAL")
    assert (mgr["employee_lwf_paise"], mgr["exempt_reason"]) == (0, "MANAGERIAL_ADMINISTRATIVE_EXEMPT")

    sup_exempt = S.calculate_lwf(400_000, "GJ", 12, effective_date=date(2026, 12, 1), is_supervisory=True)
    assert (sup_exempt["employee_lwf_paise"], sup_exempt["exempt_reason"]) == (0, "SUPERVISORY_ABOVE_350000_PAISE")

    old_mh_seed = SimpleNamespace(
        effective_from=date(2020, 1, 1),
        lwf_employee_paise=1200,
        lwf_employer_paise=3600,
        lwf_frequency="SEMI_ANNUAL",
        lwf_applicable_months=[6, 12],
        needs_ca_validation=False,
    )
    upgraded = S.calculate_lwf(2_500_000, "MH", 6, rule=old_mh_seed, effective_date=date(2026, 6, 1))
    assert (upgraded["employee_lwf_paise"], upgraded["employer_lwf_paise"], upgraded["used_corrected_seed"]) == (2500, 7500, True)

    custom_mh = SimpleNamespace(
        effective_from=date(2020, 1, 1),
        lwf_employee_paise=9900,
        lwf_employer_paise=19800,
        lwf_frequency="SEMI_ANNUAL",
        lwf_applicable_months=[6, 12],
        needs_ca_validation=False,
    )
    preserved = S.calculate_lwf(2_500_000, "MH", 6, rule=custom_mh, effective_date=date(2026, 6, 1))
    assert (preserved["employee_lwf_paise"], preserved["employer_lwf_paise"], preserved["used_corrected_seed"]) == (9900, 19800, False)


def test_establishment_threshold_variants_ka_and_od():
    # Pre-2026-01-07 (Karnataka Act 05/2025): threshold is 50 employees
    ka_pre_below = S.calculate_lwf(3_000_000, "KA", 12, effective_date=date(2025, 12, 1), establishment_employee_count=49)
    assert (ka_pre_below["employee_lwf_paise"], ka_pre_below["employer_lwf_paise"], ka_pre_below["exempt_reason"]) == (0, 0, "ESTABLISHMENT_BELOW_50_EMPLOYEES")
    ka_pre_above = S.calculate_lwf(3_000_000, "KA", 12, effective_date=date(2025, 12, 1), establishment_employee_count=50)
    assert (ka_pre_above["employee_lwf_paise"], ka_pre_above["employer_lwf_paise"]) == (5000, 10000)

    # Post-2026-01-07 (Karnataka Act 05/2026): threshold lowered to 10 employees
    ka_post_below = S.calculate_lwf(3_000_000, "KA", 12, effective_date=date(2026, 12, 1), establishment_employee_count=9)
    assert (ka_post_below["employee_lwf_paise"], ka_post_below["employer_lwf_paise"], ka_post_below["exempt_reason"]) == (0, 0, "ESTABLISHMENT_BELOW_10_EMPLOYEES")
    for count in (10, 35, 49, 50):
        ka_post_liable = S.calculate_lwf(3_000_000, "KA", 12, effective_date=date(2026, 12, 1), establishment_employee_count=count)
        assert (ka_post_liable["employee_lwf_paise"], ka_post_liable["employer_lwf_paise"], ka_post_liable["exempt_reason"]) == (5000, 10000, None)

    kl_comm = S.calculate_lwf(3_000_000, "KL", 8, effective_date=date(2026, 8, 1), establishment_type="COMMERCIAL")
    assert (kl_comm["employee_lwf_paise"], kl_comm["employer_lwf_paise"], kl_comm["frequency"]) == (5000, 5000, "MONTHLY")
