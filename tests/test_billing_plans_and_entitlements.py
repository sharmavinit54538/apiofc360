"""Unit tests for OFC360 subscription plans catalog, trial locks, limits, and migration."""

from __future__ import annotations

import importlib.util
import pathlib
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.core.exceptions import AppException
from app.models.billing import (
    BillingEntitlement,
    BillingPlan,
    BillingPlanPrice,
    BillingSubscriptionStatus,
    BillingUsage,
)
from app.services.billing_plans_catalog import (
    OFC360_PLAN_CATALOG,
    TRIAL_DURATION_DAYS,
    TRIAL_LOCKED_FEATURES,
    canonical_plan_code,
    get_plan_spec,
)
from app.services.billing_service import calculate_authoritative_quote, serialize_billing_plan
from app.services.entitlement_service import (
    assert_ai_quota,
    assert_api_quota,
    assert_can_add_employees,
    assert_feature_enabled,
    assert_resource_limit,
    assert_storage_available,
    increment_ai_usage,
)

_MIGRATION_PATH = (
    pathlib.Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "20261228163000_update_ofc360_subscription_plans.py"
)
_CID = uuid.uuid4()


def _make_ent_and_usage(spec: dict, *, is_trial: bool = False, **usage_overrides):
    ent_map = dict(spec["entitlements"])
    limits = {k: v for k, v in ent_map.items() if k.startswith("max_")}
    limits["is_trial"] = is_trial
    modules = {k: bool(v) for k, v in ent_map.items() if isinstance(v, bool)}
    modules["billing"] = True
    modules["data_export"] = True
    ent = BillingEntitlement(
        company_id=_CID,
        plan_code=spec["code"],
        max_employees=spec["max_employees"] if is_trial else spec["included_employees"],
        enabled_modules=modules,
        max_active_jobs=ent_map.get("max_active_jobs"),
        max_ai_requests_monthly=ent_map.get("max_ai_requests_monthly"),
        max_storage_mb=ent_map.get("max_storage_mb"),
        limits_json=limits,
        read_only_mode=False,
    )
    usage = BillingUsage(
        company_id=_CID,
        period_key="2026-12",
        active_employees_count=usage_overrides.get("active_employees_count", 0),
        active_jobs_count=usage_overrides.get("active_jobs_count", 0),
        ai_requests_count=usage_overrides.get("ai_requests_count", 0),
        ai_jd_generations_count=usage_overrides.get("ai_jd_generations_count", 0),
        ai_interviews_count=usage_overrides.get("ai_interviews_count", 0),
        ai_hr_messages_count=usage_overrides.get("ai_hr_messages_count", 0),
        api_requests_count=usage_overrides.get("api_requests_count", 0),
        storage_used_mb=usage_overrides.get("storage_used_mb", 0),
    )
    return ent, usage


def test_plan_catalog_pricing_limits_and_aliases():
    assert canonical_plan_code("professional") == "business_hr"
    assert canonical_plan_code("trial") == "free_trial"
    assert canonical_plan_code("free") == "free_trial"

    trial = get_plan_spec("free_trial")
    starter = get_plan_spec("starter_hr")
    pro = get_plan_spec("professional")
    ent = get_plan_spec("enterprise")
    assert all(p is not None for p in (trial, starter, pro, ent))

    assert trial["trial_days"] == TRIAL_DURATION_DAYS == 14
    assert trial["included_employees"] == 10 and trial["max_employees"] == 10
    assert trial["entitlements"]["max_storage_mb"] == 500
    assert trial["entitlements"]["max_ai_jd_generations"] == 5
    assert trial["entitlements"]["max_ai_interviews"] == 3
    assert trial["entitlements"]["max_ai_hr_messages"] == 20
    for locked in TRIAL_LOCKED_FEATURES:
        assert trial["entitlements"][locked] is False

    assert starter["base_monthly_paise"] == 250000
    assert starter["yearly_base_amount_paise"] == 2400000
    assert starter["per_employee_amount_paise"] == 9900
    assert starter["included_employees"] == 25
    assert starter["entitlements"]["max_hr_admins"] == 2
    assert starter["entitlements"]["max_locations"] == 1
    assert starter["entitlements"]["max_storage_mb"] == 5120
    assert starter["entitlements"]["max_leave_policies"] == 3
    assert starter["entitlements"]["max_shifts"] == 2
    assert starter["entitlements"]["max_active_jobs"] == 0
    assert starter["entitlements"]["max_ai_requests_monthly"] == 0
    assert starter["entitlements"]["payroll"] is True
    assert starter["entitlements"]["bank_advice_export"] is True
    assert starter["entitlements"]["payment_batch_disbursement"] is True

    assert pro["is_popular"] is True
    assert pro["base_monthly_paise"] == 499900
    assert pro["yearly_base_amount_paise"] == 4999000
    assert pro["per_employee_amount_paise"] == 7900
    assert pro["included_employees"] == 100
    assert pro["entitlements"]["max_hr_admins"] == 10
    assert pro["entitlements"]["max_locations"] == 5
    assert pro["entitlements"]["max_storage_mb"] == 25600
    assert pro["entitlements"]["max_custom_roles"] == 5
    assert pro["entitlements"]["max_leave_policies"] == 15
    assert pro["entitlements"]["max_shifts"] == 20
    assert pro["entitlements"]["max_active_jobs"] == 10
    assert pro["entitlements"]["max_ai_requests_monthly"] == 500
    assert pro["entitlements"]["max_api_requests_monthly"] == 50000

    assert ent["is_custom"] is True
    assert ent["base_monthly_paise"] == 999900
    assert ent["yearly_base_amount_paise"] == 9999000
    assert ent["per_employee_amount_paise"] == 5900
    assert ent["included_employees"] == 250
    assert ent["entitlements"]["max_storage_mb"] == 102400
    assert ent["entitlements"]["max_ai_requests_monthly"] == 5000
    assert ent["entitlements"]["max_api_requests_monthly"] == 500000
    assert ent["entitlements"]["max_hr_admins"] is None
    assert ent["entitlements"]["max_locations"] is None
    assert ent["entitlements"]["max_custom_roles"] is None
    assert ent["entitlements"]["max_active_jobs"] is None


def test_serialize_billing_plan_exact_yearly_prices():
    now = datetime.now(timezone.utc)
    for spec, expected_monthly, expected_yearly in (
        (get_plan_spec("starter_hr"), 2500.0, 24000.0),
        (get_plan_spec("professional"), 4999.0, 49990.0),
        (get_plan_spec("enterprise"), 9999.0, 99990.0),
    ):
        bp = BillingPlan(
            id=uuid.UUID(spec["id"]),
            legacy_plan_id=spec["legacy_plan_id"],
            code=spec["code"],
            name=spec["name"],
            description=spec["description"],
            plan_type=spec["plan_type"],
            is_active=True,
            is_popular=spec["is_popular"],
            is_custom=spec["is_custom"],
            is_trial_eligible=spec["is_trial_eligible"],
            trial_days=spec["trial_days"],
            included_employees=spec["included_employees"],
            min_employees=spec["min_employees"],
            max_employees=spec["max_employees"],
            display_order=spec["display_order"],
            entitlements_json=dict(spec["entitlements"]),
            features_json=list(spec["features"]),
            metadata_json=dict(spec["metadata_json"]),
            prices=[
                BillingPlanPrice(
                    id=uuid.uuid4(),
                    plan_id=uuid.UUID(spec["id"]),
                    gateway_mode="all",
                    currency="INR",
                    billing_cycle="monthly",
                    base_amount_paise=spec["base_monthly_paise"],
                    per_employee_amount_paise=spec["per_employee_amount_paise"],
                    yearly_discount_percent=Decimal("0.00"),
                    tax_rate_percent=Decimal("18.00"),
                    effective_from=now - timedelta(days=1),
                    is_active=True,
                ),
                BillingPlanPrice(
                    id=uuid.uuid4(),
                    plan_id=uuid.UUID(spec["id"]),
                    gateway_mode="all",
                    currency="INR",
                    billing_cycle="yearly",
                    base_amount_paise=spec["base_monthly_paise"],
                    per_employee_amount_paise=spec["per_employee_amount_paise"],
                    yearly_discount_percent=Decimal(spec["yearly_discount_percent"]),
                    tax_rate_percent=Decimal("18.00"),
                    effective_from=now - timedelta(days=1),
                    is_active=True,
                ),
            ],
        )
        serialized = serialize_billing_plan(bp)
        assert serialized["monthly_price"] == expected_monthly
        assert serialized["yearly_price"] == expected_yearly
        assert serialized["included_employees"] == spec["included_employees"]
        assert "limits" in serialized


@pytest.mark.asyncio
async def test_free_trial_locks_and_strict_quotas_enforced():
    ent, usage = _make_ent_and_usage(
        get_plan_spec("free_trial"),
        is_trial=True,
        active_employees_count=10,
        ai_jd_generations_count=5,
        ai_interviews_count=3,
        ai_hr_messages_count=20,
        storage_used_mb=499,
    )
    session = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock())

    with (
        patch("app.services.entitlement_service.sync_company_entitlements", new=AsyncMock(return_value=ent)),
        patch("app.services.entitlement_service.sync_company_usage", new=AsyncMock(return_value=usage)),
        patch("app.services.entitlement_service._compute_storage_bytes", new=AsyncMock(return_value=499 * 1024 * 1024)),
    ):
        for locked in ("bank_advice_export", "payment_batch_disbursement", "custom_rbac"):
            with pytest.raises(AppException) as exc:
                await assert_feature_enabled(session, _CID, locked)
            assert exc.value.status_code == 403
            assert exc.value.code == "TRIAL_FEATURE_LOCKED"

        with pytest.raises(AppException) as exc_emp:
            await assert_can_add_employees(session, _CID, additional_count=1)
        assert exc_emp.value.code == "EMPLOYEE_SEAT_LIMIT_EXCEEDED"

        with pytest.raises(AppException) as exc_jd:
            await assert_ai_quota(session, _CID, category="jd_generation")
        assert exc_jd.value.code == "AI_QUOTA_EXCEEDED"

        with pytest.raises(AppException) as exc_iv:
            await assert_ai_quota(session, _CID, category="ai_interview")
        assert exc_iv.value.code == "AI_QUOTA_EXCEEDED"

        with pytest.raises(AppException) as exc_hr:
            await assert_ai_quota(session, _CID, category="hr_assistant")
        assert exc_hr.value.code == "AI_QUOTA_EXCEEDED"

        # 2 MB upload over 499 MB / 500 MB cap must fail; 512 KB upload must succeed.
        with pytest.raises(AppException) as exc_st:
            await assert_storage_available(session, _CID, 2 * 1024 * 1024)
        assert exc_st.value.code == "STORAGE_LIMIT_EXCEEDED"
        await assert_storage_available(session, _CID, 512 * 1024)


@pytest.mark.asyncio
async def test_starter_pro_enterprise_limits_and_legacy_compat():
    session = AsyncMock()
    starter_ent, starter_usage = _make_ent_and_usage(get_plan_spec("starter_hr"), is_trial=False)
    with (
        patch("app.services.entitlement_service.sync_company_entitlements", new=AsyncMock(return_value=starter_ent)),
        patch("app.services.entitlement_service.sync_company_usage", new=AsyncMock(return_value=starter_usage)),
    ):
        await assert_feature_enabled(session, _CID, "payroll")
        await assert_feature_enabled(session, _CID, "bank_advice_export")
        await assert_feature_enabled(session, _CID, "payment_batch_disbursement")
        for blocked in ("recruitment", "ai_copilot", "ai_interview", "custom_rbac"):
            with pytest.raises(AppException) as exc:
                await assert_feature_enabled(session, _CID, blocked)
            assert exc.value.status_code == 403
        with pytest.raises(AppException):
            await assert_ai_quota(session, _CID, category="jd_generation")
        with pytest.raises(AppException):
            await assert_resource_limit(session, _CID, "max_hr_admins", 2, 1)
        with pytest.raises(AppException):
            await assert_resource_limit(session, _CID, "max_leave_policies", 3, 1)
        with pytest.raises(AppException):
            await assert_resource_limit(session, _CID, "max_shifts", 2, 1)

    pro_ent, pro_usage = _make_ent_and_usage(
        get_plan_spec("professional"),
        is_trial=False,
        active_jobs_count=10,
        ai_requests_count=500,
        api_requests_count=50000,
    )
    with (
        patch("app.services.entitlement_service.sync_company_entitlements", new=AsyncMock(return_value=pro_ent)),
        patch("app.services.entitlement_service.sync_company_usage", new=AsyncMock(return_value=pro_usage)),
    ):
        with pytest.raises(AppException) as exc_j:
            await assert_feature_enabled(session, _CID, "recruitment")
        assert exc_j.value.code == "JOB_LIMIT_EXCEEDED"
        with pytest.raises(AppException) as exc_ai:
            await assert_ai_quota(session, _CID, category="hr_assistant")
        assert exc_ai.value.code == "AI_QUOTA_EXCEEDED"
        with pytest.raises(AppException) as exc_api:
            await assert_api_quota(session, _CID)
        assert exc_api.value.status_code == 429
        await assert_resource_limit(session, _CID, "max_custom_roles", 4, 1)
        with pytest.raises(AppException):
            await assert_resource_limit(session, _CID, "max_custom_roles", 5, 1)

    ent_ent, ent_usage = _make_ent_and_usage(
        get_plan_spec("enterprise"),
        is_trial=False,
        ai_requests_count=4999,
        api_requests_count=499999,
    )
    with (
        patch("app.services.entitlement_service.sync_company_entitlements", new=AsyncMock(return_value=ent_ent)),
        patch("app.services.entitlement_service.sync_company_usage", new=AsyncMock(return_value=ent_usage)),
    ):
        await assert_resource_limit(session, _CID, "max_hr_admins", 999, 1)
        await assert_resource_limit(session, _CID, "max_custom_roles", 999, 1)
        await assert_resource_limit(session, _CID, "max_active_jobs", 999, 1)
        await assert_ai_quota(session, _CID, category="hr_assistant")
        await assert_api_quota(session, _CID)
        await increment_ai_usage(session, _CID, delta=1, category="jd_generation")
        assert ent_usage.ai_requests_count == 5000
        assert ent_usage.ai_jd_generations_count == 1

    # Non-trial legacy/test plan with payroll=True and omitted payout keys stays allowed.
    legacy_ent = BillingEntitlement(
        company_id=_CID,
        plan_code="test_enterprise_payroll",
        max_employees=100,
        enabled_modules={"payroll": True, "core_hr": True},
        limits_json={"is_trial": False},
        read_only_mode=False,
    )
    with patch("app.services.entitlement_service.sync_company_entitlements", new=AsyncMock(return_value=legacy_ent)):
        await assert_feature_enabled(session, _CID, "bank_advice_export")
        await assert_feature_enabled(session, _CID, "payment_batch_disbursement")


def test_update_plans_migration_idempotent_and_reversible():
    spec = importlib.util.spec_from_file_location("update_ofc360_plans_mig", _MIGRATION_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                """
                CREATE TABLE subscription_plans (
                    id TEXT PRIMARY KEY, plan_id TEXT UNIQUE, plan_code TEXT UNIQUE,
                    name TEXT, description TEXT, currency TEXT, base_monthly_price NUMERIC,
                    included_employees INTEGER, per_employee_monthly_price NUMERIC,
                    yearly_discount_percent NUMERIC, tax_rate_percent NUMERIC,
                    min_employees INTEGER, max_employees INTEGER,
                    is_active BOOLEAN, is_popular BOOLEAN, is_custom BOOLEAN,
                    display_order INTEGER, features JSON
                )
                """
            )
        )
        conn.execute(
            sa.text(
                """
                CREATE TABLE billing_plans (
                    id TEXT PRIMARY KEY, legacy_plan_id TEXT UNIQUE, code TEXT UNIQUE,
                    name TEXT, description TEXT, plan_type TEXT,
                    is_active BOOLEAN, is_popular BOOLEAN, is_custom BOOLEAN,
                    is_trial_eligible BOOLEAN, trial_days INTEGER,
                    included_employees INTEGER, min_employees INTEGER, max_employees INTEGER,
                    display_order INTEGER, entitlements_json JSON, features_json JSON,
                    metadata_json JSON, is_deleted BOOLEAN DEFAULT 0
                )
                """
            )
        )
        conn.execute(
            sa.text(
                """
                CREATE TABLE billing_plan_prices (
                    id TEXT PRIMARY KEY, plan_id TEXT, gateway_mode TEXT, currency TEXT,
                    billing_cycle TEXT, base_amount_paise INTEGER, per_employee_amount_paise INTEGER,
                    yearly_discount_percent NUMERIC, tax_rate_percent NUMERIC, is_active BOOLEAN
                )
                """
            )
        )
        conn.execute(
            sa.text(
                """
                CREATE TABLE billing_entitlements (
                    id TEXT PRIMARY KEY, company_id TEXT, plan_code TEXT,
                    max_active_jobs INTEGER, max_ai_requests_monthly INTEGER, max_storage_mb INTEGER
                )
                """
            )
        )
        conn.execute(
            sa.text(
                """
                CREATE TABLE billing_usage (
                    id TEXT PRIMARY KEY, company_id TEXT, period_key TEXT,
                    active_employees_count INTEGER, active_jobs_count INTEGER,
                    ai_requests_count INTEGER, storage_used_mb INTEGER
                )
                """
            )
        )
        # Seed old Starter row + entitlement row
        old_id = "10000000-0000-4000-8000-000000000001"
        conn.execute(
            sa.text(
                "INSERT INTO subscription_plans (id, plan_id, plan_code, name, base_monthly_price, included_employees, per_employee_monthly_price) VALUES (:id, 'starter', 'starter_hr', 'Starter HR', 2499, 50, 39)"
            ),
            {"id": old_id},
        )
        conn.execute(
            sa.text(
                "INSERT INTO billing_plans (id, legacy_plan_id, code, name, included_employees) VALUES (:id, 'starter', 'starter_hr', 'Starter HR', 50)"
            ),
            {"id": old_id},
        )
        conn.execute(
            sa.text(
                "INSERT INTO billing_entitlements (id, company_id, plan_code, max_active_jobs, max_ai_requests_monthly, max_storage_mb) VALUES ('e1', 'c1', 'starter_hr', 10, 500, 5120)"
            )
        )

        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()
            mod.upgrade()

        plan_rows = conn.execute(
            sa.text("SELECT code, name, included_employees, is_popular FROM billing_plans ORDER BY display_order")
        ).fetchall()
        assert [(r[0], r[1], r[2], bool(r[3])) for r in plan_rows] == [
            ("free_trial", "Free Trial", 10, False),
            ("starter_hr", "Starter", 25, False),
            ("business_hr", "Professional", 100, True),
            ("enterprise", "Enterprise", 250, False),
        ]
        ent_row = conn.execute(
            sa.text("SELECT max_active_jobs, max_ai_requests_monthly, max_storage_mb FROM billing_entitlements WHERE id = 'e1'")
        ).fetchone()
        assert tuple(ent_row) == (0, 0, 5120)
        assert conn.execute(sa.text("SELECT COUNT(*) FROM billing_plan_prices")).scalar_one() == 8

        with Operations.context(ctx):
            mod.downgrade()
        assert "limits_json" not in {c["name"] for c in sa.inspect(conn).get_columns("billing_entitlements")}
        assert "api_requests_count" not in {c["name"] for c in sa.inspect(conn).get_columns("billing_usage")}


@pytest.mark.asyncio
async def test_calculate_authoritative_quote_exact_pricing_and_rejections():
    now = datetime.now(timezone.utc)
    company = MagicMock(id=_CID)
    customer = MagicMock(
        country="IN",
        state_code="MH",
        place_of_supply_state_code="MH",
        tax_exempt=False,
    )
    supplier = {"state_code": "MH", "gst_enabled": True}

    def _build_plan_and_price(code: str, cycle: str):
        spec = get_plan_spec(code)
        bp = BillingPlan(
            id=uuid.UUID(spec["id"]),
            legacy_plan_id=spec["legacy_plan_id"],
            code=spec["code"],
            name=spec["name"],
            description=spec["description"],
            plan_type=spec["plan_type"],
            is_active=True,
            is_popular=spec["is_popular"],
            is_custom=spec["is_custom"],
            is_trial_eligible=spec["is_trial_eligible"],
            trial_days=spec["trial_days"],
            included_employees=spec["included_employees"],
            min_employees=spec["min_employees"],
            max_employees=spec["max_employees"],
            display_order=spec["display_order"],
            entitlements_json=dict(spec["entitlements"]),
            features_json=list(spec["features"]),
            metadata_json=dict(spec["metadata_json"]),
        )
        price = BillingPlanPrice(
            id=uuid.uuid4(),
            plan_id=bp.id,
            gateway_mode="all",
            currency="INR",
            billing_cycle=cycle,
            base_amount_paise=spec["base_monthly_paise"],
            per_employee_amount_paise=spec["per_employee_amount_paise"],
            yearly_discount_percent=Decimal(spec["yearly_discount_percent"] if cycle == "yearly" else "0.00"),
            tax_rate_percent=Decimal("18.00"),
            effective_from=now - timedelta(days=1),
            is_active=True,
        )
        return bp, price

    session = AsyncMock()
    with (
        patch("app.services.billing_service.get_or_create_billing_customer", new=AsyncMock(return_value=customer)),
        patch("app.services.billing_service.get_supplier_snapshot", new=AsyncMock(return_value=supplier)),
    ):
        starter_bp, starter_yr = _build_plan_and_price("starter_hr", "yearly")
        with (
            patch("app.services.billing_service.resolve_billing_plan", new=AsyncMock(return_value=starter_bp)),
            patch("app.services.billing_service.resolve_plan_price", new=AsyncMock(return_value=starter_yr)),
        ):
            q = await calculate_authoritative_quote(
                session, company=company, plan_code="starter_hr", billing_cycle="yearly", employee_count=25, gateway_mode="test"
            )
            assert q.taxable_amount_paise == 2400000

        pro_bp, pro_yr = _build_plan_and_price("professional", "yearly")
        with (
            patch("app.services.billing_service.resolve_billing_plan", new=AsyncMock(return_value=pro_bp)),
            patch("app.services.billing_service.resolve_plan_price", new=AsyncMock(return_value=pro_yr)),
        ):
            q = await calculate_authoritative_quote(
                session, company=company, plan_code="professional", billing_cycle="yearly", employee_count=100, gateway_mode="test"
            )
            assert q.taxable_amount_paise == 4999000

        pro_bp_m, pro_mo = _build_plan_and_price("professional", "monthly")
        with (
            patch("app.services.billing_service.resolve_billing_plan", new=AsyncMock(return_value=pro_bp_m)),
            patch("app.services.billing_service.resolve_plan_price", new=AsyncMock(return_value=pro_mo)),
        ):
            q = await calculate_authoritative_quote(
                session, company=company, plan_code="professional", billing_cycle="monthly", employee_count=101, gateway_mode="test"
            )
            assert q.taxable_amount_paise == 499900 + 7900

        ent_bp, _ = _build_plan_and_price("enterprise", "monthly")
        with patch("app.services.billing_service.resolve_billing_plan", new=AsyncMock(return_value=ent_bp)):
            with pytest.raises(AppException) as exc_ent:
                await calculate_authoritative_quote(
                    session, company=company, plan_code="enterprise", billing_cycle="monthly", gateway_mode="test"
                )
            assert exc_ent.value.code == "CUSTOM_PLAN_REQUIRES_SALES"

        trial_bp, _ = _build_plan_and_price("free_trial", "monthly")
        with patch("app.services.billing_service.resolve_billing_plan", new=AsyncMock(return_value=trial_bp)):
            with pytest.raises(AppException) as exc_tr:
                await calculate_authoritative_quote(
                    session, company=company, plan_code="free_trial", billing_cycle="monthly", gateway_mode="test"
                )
            assert exc_tr.value.code == "FREE_PLAN_NO_CHECKOUT"
