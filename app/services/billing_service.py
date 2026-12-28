"""Authoritative multi-tenant SaaS billing, Razorpay checkout, subscription, and refund service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from fastapi import status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import settings
from app.core.exceptions import AppException
from app.models.billing import (
    BillingAuditLog,
    BillingCheckoutSession,
    BillingCoupon,
    BillingCouponRedemption,
    BillingCustomer,
    BillingInvoice,
    BillingOrder,
    BillingPayment,
    BillingPaymentAttempt,
    BillingPaymentStatus,
    BillingPlan,
    BillingPlanPrice,
    BillingPlatformPolicy,
    BillingRefund,
    BillingSubscription,
    BillingSubscriptionEvent,
    BillingSubscriptionItem,
    BillingSubscriptionStatus,
    CheckoutSessionStatus,
    RefundStatus,
)
from app.models.company import Company
from app.models.subscription import Subscription
from app.models.subscription_plan import SubscriptionPlan
from app.services.billing_plans_catalog import (
    LIMIT_KEYS,
    OFC360_PLAN_CATALOG,
    TRIAL_DURATION_DAYS,
    TRIAL_MAX_EMPLOYEES,
    canonical_plan_code,
)
from app.services.billing_notification_service import send_billing_email
from app.services.entitlement_service import (
    evaluate_effective_subscription_status,
    get_platform_policy,
    sync_company_entitlements,
    sync_company_usage,
)
from app.services.gst_invoice_service import (
    calculate_gst_breakdown,
    create_credit_note_for_refund,
    derive_state_code,
    ensure_invoice_for_payment,
    format_inr,
    get_supplier_snapshot,
    normalize_country_code,
    normalize_gstin,
)
from app.services.payment_evidence import capture_problem, provider_timestamp
from app.services.razorpay_service import razorpay_service

logger = logging.getLogger(__name__)

_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9_.:-]")

VALID_SUBSCRIPTION_TRANSITIONS: Dict[str, set[str]] = {
    BillingSubscriptionStatus.FREE.value: {
        BillingSubscriptionStatus.TRIALING.value,
        BillingSubscriptionStatus.PENDING.value,
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.CANCELLED.value,
        BillingSubscriptionStatus.EXPIRED.value,
    },
    BillingSubscriptionStatus.TRIALING.value: {
        BillingSubscriptionStatus.PENDING.value,
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.CANCELLED.value,
        BillingSubscriptionStatus.EXPIRED.value,
    },
    BillingSubscriptionStatus.PENDING.value: {
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.TRIALING.value,
        BillingSubscriptionStatus.PAST_DUE.value,
        BillingSubscriptionStatus.CANCELLED.value,
        BillingSubscriptionStatus.EXPIRED.value,
    },
    BillingSubscriptionStatus.ACTIVE.value: {
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.PAST_DUE.value,
        BillingSubscriptionStatus.GRACE_PERIOD.value,
        BillingSubscriptionStatus.PAUSED.value,
        BillingSubscriptionStatus.HALTED.value,
        BillingSubscriptionStatus.CANCELLED.value,
        BillingSubscriptionStatus.EXPIRED.value,
    },
    BillingSubscriptionStatus.PAST_DUE.value: {
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.GRACE_PERIOD.value,
        BillingSubscriptionStatus.HALTED.value,
        BillingSubscriptionStatus.CANCELLED.value,
        BillingSubscriptionStatus.EXPIRED.value,
    },
    BillingSubscriptionStatus.GRACE_PERIOD.value: {
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.CANCELLED.value,
        BillingSubscriptionStatus.EXPIRED.value,
    },
    BillingSubscriptionStatus.PAUSED.value: {
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.CANCELLED.value,
        BillingSubscriptionStatus.EXPIRED.value,
    },
    BillingSubscriptionStatus.HALTED.value: {
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.CANCELLED.value,
        BillingSubscriptionStatus.EXPIRED.value,
    },
    BillingSubscriptionStatus.CANCELLED.value: {
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.PENDING.value,
    },
    BillingSubscriptionStatus.EXPIRED.value: {
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.PENDING.value,
    },
}


def _round_paise(val: Decimal) -> int:
    return int(val.to_integral_value(rounding=ROUND_HALF_UP))


def _active_mode() -> str:
    mode = razorpay_service.detected_mode
    return mode if mode in {"test", "live"} else "test"


def _normalize_cycle(cycle: Optional[str]) -> str:
    c = (cycle or "monthly").strip().lower()
    if c == "annual":
        c = "yearly"
    if c not in {"monthly", "yearly"}:
        raise AppException(
            message="billing_cycle must be either 'monthly' or 'yearly'.",
            status_code=status.HTTP_400_BAD_REQUEST,
            code="INVALID_BILLING_CYCLE",
            field="billing_cycle",
        )
    return c


def _cycle_days(cycle: str) -> int:
    return 365 if cycle == "yearly" else 30


def _request_digest(payload: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AuthoritativeQuote:
    plan: BillingPlan
    price: BillingPlanPrice
    billing_cycle: str
    employee_count: int
    included_employees: int
    extra_employees: int
    currency: str
    base_amount_paise: int
    annual_discount_paise: int
    coupon: Optional[BillingCoupon]
    coupon_discount_paise: int
    total_discount_paise: int
    taxable_amount_paise: int
    cgst_paise: int
    sgst_paise: int
    igst_paise: int
    tax_amount_paise: int
    total_amount_paise: int
    tax_rate_percent: Decimal
    cgst_rate_percent: Decimal
    sgst_rate_percent: Decimal
    igst_rate_percent: Decimal
    tax_treatment: str
    proration_credit_paise: int
    place_of_supply_state_code: Optional[str]


async def record_billing_audit(
    session: AsyncSession,
    *,
    company_id: Optional[uuid.UUID],
    action: str,
    resource_type: str,
    resource_id: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    before_state: Optional[Dict[str, Any]] = None,
    after_state: Optional[Dict[str, Any]] = None,
    gateway_mode: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> BillingAuditLog:
    entry = BillingAuditLog(
        company_id=company_id,
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        gateway_mode=gateway_mode or _active_mode(),
        before_state_json=before_state,
        after_state_json=after_state,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    session.add(entry)
    await session.flush()
    return entry


async def _transition_subscription(
    session: AsyncSession,
    subscription: BillingSubscription,
    *,
    to_status: str,
    event_type: str,
    source: str = "api",
    actor_user_id: Optional[uuid.UUID] = None,
    payload: Optional[Dict[str, Any]] = None,
    force: bool = False,
) -> None:
    from_status = subscription.status
    allowed = VALID_SUBSCRIPTION_TRANSITIONS.get(from_status, set())
    if not force and to_status != from_status and to_status not in allowed:
        raise AppException(
            message=f"Invalid subscription transition from {from_status} to {to_status}.",
            status_code=status.HTTP_409_CONFLICT,
            code="INVALID_SUBSCRIPTION_TRANSITION",
        )
    subscription.status = to_status
    event = BillingSubscriptionEvent(
        subscription_id=subscription.id,
        company_id=subscription.company_id,
        event_type=event_type,
        from_status=from_status,
        to_status=to_status,
        actor_user_id=actor_user_id,
        source=source,
        payload_json=payload,
    )
    session.add(event)
    await session.flush()


async def ensure_billing_plans_synced(session: AsyncSession) -> List[BillingPlan]:
    """Ensure billing_plans / billing_plan_prices contain all canonical OFC360 plans."""
    existing = (
        await session.execute(
            select(BillingPlan).where(BillingPlan.is_deleted.is_(False)).order_by(BillingPlan.display_order.asc())
        )
    ).scalars().all()
    if existing:
        existing_codes = {p.code for p in existing}
        missing_specs = [s for s in OFC360_PLAN_CATALOG if s["code"] not in existing_codes]
        if not missing_specs:
            return list(existing)
    else:
        missing_specs = list(OFC360_PLAN_CATALOG)

    created: List[BillingPlan] = []
    for spec in missing_specs:
        bp = BillingPlan(
            id=uuid.UUID(spec["id"]),
            legacy_plan_id=spec["legacy_plan_id"],
            code=spec["code"],
            name=spec["name"],
            description=spec["description"],
            plan_type=spec["plan_type"],
            is_active=bool(spec["is_active"]),
            is_popular=bool(spec["is_popular"]),
            is_custom=bool(spec["is_custom"]),
            is_trial_eligible=bool(spec["is_trial_eligible"]),
            trial_days=int(spec["trial_days"]),
            included_employees=int(spec["included_employees"]),
            min_employees=int(spec["min_employees"]),
            max_employees=spec["max_employees"],
            display_order=int(spec["display_order"]),
            entitlements_json=dict(spec["entitlements"]),
            features_json=list(spec["features"]),
            metadata_json=dict(spec["metadata_json"]),
        )
        session.add(bp)
        await session.flush()
        for cycle, y_disc in (("monthly", Decimal("0.00")), ("yearly", Decimal(spec["yearly_discount_percent"]))):
            session.add(
                BillingPlanPrice(
                    plan_id=bp.id,
                    gateway_mode="all",
                    currency=spec["currency"],
                    billing_cycle=cycle,
                    base_amount_paise=int(spec["base_monthly_paise"]),
                    per_employee_amount_paise=int(spec["per_employee_amount_paise"]),
                    yearly_discount_percent=y_disc,
                    tax_rate_percent=Decimal(spec["tax_rate_percent"]),
                    is_active=True,
                )
            )
        created.append(bp)
    await session.flush()
    return sorted([*existing, *created], key=lambda p: p.display_order)


async def resolve_billing_plan(
    session: AsyncSession,
    *,
    plan_id: Optional[str] = None,
    plan_code: Optional[str] = None,
    allow_inactive: bool = False,
) -> BillingPlan:
    await ensure_billing_plans_synced(session)
    clean_id = (plan_id or "").strip().lower()
    clean_code = (plan_code or "").strip().lower()
    if not clean_id and not clean_code:
        raise AppException(message="A valid plan_id or plan_code is required.", status_code=400, code="INVALID_SUBSCRIPTION_PLAN")

    async def _lookup(ident: str) -> Optional[BillingPlan]:
        aliased = canonical_plan_code(ident) or ident
        clauses = [
            func.lower(BillingPlan.legacy_plan_id) == ident,
            func.lower(BillingPlan.code) == ident,
            func.lower(BillingPlan.code) == aliased,
        ]
        try:
            u = uuid.UUID(ident)
            clauses.append(BillingPlan.id == u)
        except ValueError:
            pass
        return (
            await session.execute(select(BillingPlan).where(BillingPlan.is_deleted.is_(False), or_(*clauses)))
        ).scalar_one_or_none()

    by_id = await _lookup(clean_id) if clean_id else None
    by_code = await _lookup(clean_code) if clean_code else None
    if clean_id and by_id is None:
        raise AppException(message=f"Subscription plan '{clean_id}' does not exist.", status_code=400, code="INVALID_SUBSCRIPTION_PLAN", field="plan_id")
    if clean_code and by_code is None:
        raise AppException(message=f"Subscription plan code '{clean_code}' does not exist.", status_code=400, code="INVALID_SUBSCRIPTION_PLAN", field="plan_code")
    if by_id is not None and by_code is not None and by_id.id != by_code.id:
        raise AppException(message="plan_id and plan_code refer to different plans.", status_code=400, code="SUBSCRIPTION_PLAN_MISMATCH")

    plan = by_id or by_code
    assert plan is not None
    if not allow_inactive and not plan.is_active:
        raise AppException(message=f"Plan '{plan.name}' is currently inactive.", status_code=400, code="INACTIVE_SUBSCRIPTION_PLAN")
    return plan


async def resolve_plan_price(
    session: AsyncSession,
    *,
    plan: BillingPlan,
    billing_cycle: str,
    gateway_mode: Optional[str] = None,
) -> BillingPlanPrice:
    mode = gateway_mode or _active_mode()
    cycle = _normalize_cycle(billing_cycle)
    stmt = (
        select(BillingPlanPrice)
        .where(
            BillingPlanPrice.plan_id == plan.id,
            BillingPlanPrice.billing_cycle == cycle,
            BillingPlanPrice.is_active.is_(True),
            BillingPlanPrice.effective_from <= func.now(),
            or_(BillingPlanPrice.effective_to.is_(None), BillingPlanPrice.effective_to > func.now()),
            BillingPlanPrice.gateway_mode.in_([mode, "all"]),
        )
        .order_by(BillingPlanPrice.gateway_mode.desc(), BillingPlanPrice.effective_from.desc())
    )
    price = (await session.execute(stmt)).scalars().first()
    if price is None:
        raise AppException(
            message=f"No active {cycle} pricing schedule found for plan '{plan.name}'.",
            status_code=400,
            code="PLAN_PRICE_NOT_CONFIGURED",
        )
    return price


def serialize_billing_plan(plan: BillingPlan) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    prices_by_cycle = {
        p.billing_cycle: p for p in sorted(plan.prices or [], key=lambda p: (p.gateway_mode != "all", p.effective_from))
        if p.is_active and p.gateway_mode in {_active_mode(), "all"}
        and p.effective_from <= now and (not p.effective_to or p.effective_to > now)
    }
    monthly = prices_by_cycle.get("monthly")
    yearly = prices_by_cycle.get("yearly") or monthly
    base_m = Decimal(monthly.base_amount_paise if monthly else 0) / Decimal("100")
    per_emp = Decimal(monthly.per_employee_amount_paise if monthly else 0) / Decimal("100")
    y_disc = Decimal(str(yearly.yearly_discount_percent if yearly else 0))
    meta = dict(plan.metadata_json or {})
    if meta.get("yearly_base_amount_paise") is not None:
        y_net_paise = int(meta["yearly_base_amount_paise"])
        y_net = (Decimal(y_net_paise) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        y_gross = Decimal(yearly.base_amount_paise if yearly else 0) * 12 / 100
        y_net = (y_gross * (Decimal("100") - y_disc) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        y_net_paise = _round_paise(y_net * Decimal("100"))
    tax_rate = Decimal(str((monthly or yearly).tax_rate_percent if (monthly or yearly) else Decimal("18.00")))
    ent = dict(plan.entitlements_json or {})
    limits = {k: ent.get(k) for k in LIMIT_KEYS if k in ent}

    return {
        "id": str(plan.id),
        "plan_id": plan.legacy_plan_id,
        "plan_code": plan.code,
        "name": plan.name,
        "description": plan.description or "",
        "plan_type": plan.plan_type,
        "currency": (monthly.currency if monthly else "INR").upper(),
        "base_monthly_price": float(base_m),
        "monthly_price": float(base_m),
        "yearly_price": float(y_net),
        "yearly_base_amount_paise": y_net_paise,
        "pricing_versions": {cycle: str(price.id) for cycle, price in prices_by_cycle.items()},
        "base_monthly_paise": int(monthly.base_amount_paise if monthly else 0),
        "per_employee_monthly_paise": int(monthly.per_employee_amount_paise if monthly else 0),
        "per_employee_monthly_price": float(per_emp),
        "per_employee_rate": float(per_emp),
        "included_employees": int(plan.included_employees),
        "seats": int(plan.included_employees),
        "min_employees": int(plan.min_employees),
        "max_employees": plan.max_employees,
        "yearly_discount_percent": float(y_disc),
        "tax_rate_percent": float(tax_rate),
        "is_active": bool(plan.is_active),
        "is_popular": bool(plan.is_popular),
        "is_custom": bool(plan.is_custom),
        "is_trial_eligible": bool(plan.is_trial_eligible),
        "trial_days": int(plan.trial_days),
        "razorpay_monthly_plan_id": monthly.razorpay_plan_id if monthly else None,
        "razorpay_yearly_plan_id": yearly.razorpay_plan_id if yearly else None,
        "entitlements": ent,
        "limits": limits,
        "metadata": meta,
        "features": list(plan.features_json or []),
    }


async def get_or_create_billing_customer(
    session: AsyncSession,
    *,
    company: Company,
    gateway_mode: Optional[str] = None,
) -> BillingCustomer:
    mode = gateway_mode or _active_mode()
    customer = (
        await session.execute(
            select(BillingCustomer).where(
                BillingCustomer.company_id == company.id,
                BillingCustomer.gateway_mode == mode,
            )
        )
    ).scalar_one_or_none()
    cp = company.company_profile or {}
    if customer is not None:
        normalized_country = normalize_country_code(customer.country or cp.get("country"))
        if customer.country != normalized_country and normalized_country == "IN":
            customer.country = "IN"
        derived_state = derive_state_code(
            customer.state_code or cp.get("state_code") or cp.get("state"),
            customer.gstin or cp.get("gstin"),
        )
        if derived_state:
            if not customer.state_code:
                customer.state_code = derived_state
            if not customer.place_of_supply_state_code:
                customer.place_of_supply_state_code = derived_state
        await session.flush()
        return customer

    derived_state = derive_state_code(cp.get("state_code") or cp.get("state"), cp.get("gstin"))
    customer = BillingCustomer(
        company_id=company.id,
        gateway_mode=mode,
        legal_name=cp.get("legal_name") or company.name,
        billing_email=cp.get("billing_email") or cp.get("email"),
        billing_phone=cp.get("phone"),
        address_line1=cp.get("address"),
        city=cp.get("city"),
        state=cp.get("state"),
        state_code=derived_state,
        postal_code=cp.get("postal_code"),
        country=normalize_country_code(cp.get("country")),
        gstin=cp.get("gstin"),
        place_of_supply_state_code=derived_state,
    )
    session.add(customer)
    await session.flush()
    return customer


async def validate_coupon_for_company(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    coupon_code: str,
    plan_code: str,
    billing_cycle: str,
    order_base_paise: int,
) -> Tuple[BillingCoupon, int]:
    clean = (coupon_code or "").strip().upper()
    if not clean:
        raise AppException(message="Coupon code cannot be empty.", status_code=400, code="INVALID_COUPON")

    coupon = (
        await session.execute(
            select(BillingCoupon).where(
                func.upper(BillingCoupon.code) == clean,
                BillingCoupon.is_deleted.is_(False),
            )
        )
    ).scalar_one_or_none()
    if coupon is None or not coupon.is_active:
        raise AppException(message=f"Coupon '{clean}' is invalid or inactive.", status_code=400, code="INVALID_COUPON")

    now = datetime.now(timezone.utc)
    if coupon.valid_from and coupon.valid_from > now:
        raise AppException(message="This coupon is not active yet.", status_code=400, code="COUPON_NOT_STARTED")
    if coupon.valid_until and coupon.valid_until < now:
        raise AppException(message="This coupon has expired.", status_code=400, code="COUPON_EXPIRED")

    if coupon.applicable_plan_codes and plan_code.lower() not in [str(p).lower() for p in coupon.applicable_plan_codes]:
        raise AppException(message="Coupon is not valid for the selected plan.", status_code=400, code="COUPON_PLAN_INELIGIBLE")
    if coupon.applicable_cycles and billing_cycle.lower() not in [str(c).lower() for c in coupon.applicable_cycles]:
        raise AppException(message="Coupon is not valid for the selected billing cycle.", status_code=400, code="COUPON_CYCLE_INELIGIBLE")

    if coupon.min_order_paise is not None and order_base_paise < int(coupon.min_order_paise):
        raise AppException(
            message=f"Minimum order value of {format_inr(int(coupon.min_order_paise))} required for this coupon.",
            status_code=400,
            code="COUPON_MIN_ORDER_NOT_MET",
        )

    if coupon.max_redemptions is not None and int(coupon.redemption_count or 0) >= int(coupon.max_redemptions):
        raise AppException(message="Coupon redemption limit has been reached.", status_code=400, code="COUPON_EXHAUSTED")

    company_uses = (
        await session.execute(
            select(func.count(BillingCouponRedemption.id)).where(
                BillingCouponRedemption.coupon_id == coupon.id,
                BillingCouponRedemption.company_id == company_id,
                BillingCouponRedemption.status == "redeemed",
            )
        )
    ).scalar() or 0
    if int(company_uses) >= int(coupon.max_redemptions_per_company or 1):
        raise AppException(message="Your organization has already redeemed this coupon.", status_code=400, code="COUPON_ALREADY_REDEEMED")

    if coupon.discount_type == "percentage":
        pct = Decimal(str(coupon.discount_percent or 0))
        disc = _round_paise(Decimal(order_base_paise) * pct / Decimal("100"))
        if coupon.max_discount_paise is not None:
            disc = min(disc, int(coupon.max_discount_paise))
    else:
        disc = int(coupon.discount_amount_paise or 0)

    disc = max(0, min(disc, order_base_paise))
    return coupon, disc


async def calculate_authoritative_quote(
    session: AsyncSession,
    *,
    company: Company,
    plan_id: Optional[str] = None,
    plan_code: Optional[str] = None,
    billing_cycle: str = "monthly",
    employee_count: Optional[int] = None,
    coupon_code: Optional[str] = None,
    apply_proration: bool = False,
    gateway_mode: Optional[str] = None,
) -> AuthoritativeQuote:
    mode = gateway_mode or _active_mode()
    cycle = _normalize_cycle(billing_cycle)
    plan = await resolve_billing_plan(session, plan_id=plan_id, plan_code=plan_code)
    if plan.is_custom or plan.plan_type == "custom":
        raise AppException(message="Please contact sales for a custom enterprise plan.", status_code=400, code="CUSTOM_PLAN_REQUIRES_SALES")
    if plan.plan_type in {"free", "trial"}:
        raise AppException(message="Free/trial plans do not require paid checkout.", status_code=400, code="FREE_PLAN_NO_CHECKOUT")

    price = await resolve_plan_price(session, plan=plan, billing_cycle=cycle, gateway_mode=mode)
    included = int(plan.included_employees or 25)
    resolved_emp = included if employee_count is None else int(employee_count)
    min_emp = int(plan.min_employees or 1)
    if resolved_emp < min_emp:
        raise AppException(message=f"Employee count must be at least {min_emp}.", status_code=400, code="INVALID_EMPLOYEE_COUNT", field="employee_count")
    if plan.max_employees is not None and resolved_emp > int(plan.max_employees):
        raise AppException(message=f"Employee count cannot exceed {int(plan.max_employees)} for plan '{plan.name}'.", status_code=400, code="EMPLOYEE_LIMIT_EXCEEDED", field="employee_count")

    extra_emp = max(0, resolved_emp - included)
    monthly_base = int(price.base_amount_paise)
    monthly_extra = extra_emp * int(price.per_employee_amount_paise)
    monthly_gross = monthly_base + monthly_extra
    if cycle == "yearly":
        base_paise = monthly_gross * 12
        y_disc_pct = Decimal(str(price.yearly_discount_percent or 0))
        yearly_base_override = (plan.metadata_json or {}).get("yearly_base_amount_paise")
        if yearly_base_override is not None:
            target_yearly_base = int(yearly_base_override)
            extra_annual = monthly_extra * 12
            extra_disc = _round_paise(Decimal(extra_annual) * y_disc_pct / Decimal("100"))
            annual_disc = max(0, (monthly_base * 12 - target_yearly_base) + extra_disc)
        else:
            annual_disc = _round_paise(Decimal(base_paise) * y_disc_pct / Decimal("100"))
    else:
        base_paise = monthly_gross
        annual_disc = 0

    after_annual = max(0, base_paise - annual_disc)
    coupon_obj: Optional[BillingCoupon] = None
    coupon_disc = 0
    if coupon_code and coupon_code.strip():
        coupon_obj, coupon_disc = await validate_coupon_for_company(
            session,
            company_id=company.id,
            coupon_code=coupon_code,
            plan_code=plan.code,
            billing_cycle=cycle,
            order_base_paise=after_annual,
        )

    proration_credit = 0
    if apply_proration:
        policy = await get_platform_policy(session)
        if policy.upgrade_proration_enabled:
            active_sub = (
                await session.execute(
                    select(BillingSubscription).where(
                        BillingSubscription.company_id == company.id,
                        BillingSubscription.gateway_mode == mode,
                        BillingSubscription.status == BillingSubscriptionStatus.ACTIVE.value,
                    )
                )
            ).scalar_one_or_none()
            if active_sub and active_sub.current_period_start and active_sub.current_period_end and active_sub.unit_amount_paise > 0:
                now = datetime.now(timezone.utc)
                tick = timedelta(microseconds=1)
                duration = max(1, (active_sub.current_period_end - active_sub.current_period_start) // tick)
                remaining = min(duration, max(0, (active_sub.current_period_end - now) // tick))
                basis = int((active_sub.metadata_json or {}).get("taxable_paise", 0))
                if active_sub.plan_id != plan.id or active_sub.seat_limit != resolved_emp or active_sub.billing_cycle != cycle:
                    proration_credit = _round_paise(Decimal(basis) * remaining / duration)

    total_discount = min(base_paise, annual_disc + coupon_disc + proration_credit)
    taxable_paise = max(0, base_paise - total_discount)

    customer = await get_or_create_billing_customer(session, company=company, gateway_mode=mode)
    customer_country = normalize_country_code(customer.country)
    supplier = await get_supplier_snapshot(session)
    gst = calculate_gst_breakdown(
        taxable_paise=taxable_paise,
        tax_rate_percent=Decimal(str(price.tax_rate_percent if price.tax_rate_percent is not None else Decimal("18.00"))),
        supplier_state_code=supplier.get("state_code"),
        customer_state_code=customer.state_code,
        place_of_supply_state_code=customer.place_of_supply_state_code or customer.state_code,
        customer_country=customer_country,
        tax_exempt=bool(customer.tax_exempt),
        gst_enabled=bool(supplier.get("gst_enabled", True)),
    )

    if customer_country != "IN" and not customer.tax_exempt:
        raise AppException(message="International tax treatment requires review.", status_code=409, code="TAX_REVIEW_REQUIRED")
    if gst.total_paise < 100:
        raise AppException(
            message="Payable total must be at least INR 1.00 (100 paise) for online gateway payment.",
            status_code=status.HTTP_400_BAD_REQUEST,
            code="INVALID_PAYMENT_AMOUNT",
        )

    return AuthoritativeQuote(
        plan=plan,
        price=price,
        billing_cycle=cycle,
        employee_count=resolved_emp,
        included_employees=included,
        extra_employees=extra_emp,
        currency=(price.currency or "INR").upper(),
        base_amount_paise=base_paise,
        annual_discount_paise=annual_disc,
        coupon=coupon_obj,
        coupon_discount_paise=coupon_disc,
        total_discount_paise=total_discount,
        taxable_amount_paise=taxable_paise,
        cgst_paise=gst.cgst_paise,
        sgst_paise=gst.sgst_paise,
        igst_paise=gst.igst_paise,
        tax_amount_paise=gst.tax_paise,
        total_amount_paise=gst.total_paise,
        tax_rate_percent=gst.tax_rate_percent,
        cgst_rate_percent=gst.cgst_rate_percent,
        sgst_rate_percent=gst.sgst_rate_percent,
        igst_rate_percent=gst.igst_rate_percent,
        tax_treatment=gst.tax_treatment,
        proration_credit_paise=proration_credit,
        place_of_supply_state_code=gst.place_of_supply_state_code,
    )


def serialize_quote(q: AuthoritativeQuote) -> Dict[str, Any]:
    def _inr(p: int) -> float:
        return float((Decimal(p) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    return {
        "plan_id": q.plan.legacy_plan_id,
        "plan_uuid": str(q.plan.id),
        "pricing_version": str(q.price.id),
        "plan_code": q.plan.code,
        "plan_name": q.plan.name,
        "billing_cycle": q.billing_cycle,
        "employee_count": q.employee_count,
        "included_employees": q.included_employees,
        "extra_employees": q.extra_employees,
        "currency": q.currency,
        "base_amount_paise": q.base_amount_paise,
        "annual_discount_paise": q.annual_discount_paise,
        "coupon_code": q.coupon.code if q.coupon else None,
        "coupon_discount_paise": q.coupon_discount_paise,
        "proration_credit_paise": q.proration_credit_paise,
        "discount_amount_paise": q.total_discount_paise,
        "taxable_amount_paise": q.taxable_amount_paise,
        "cgst_paise": q.cgst_paise,
        "sgst_paise": q.sgst_paise,
        "igst_paise": q.igst_paise,
        "tax_amount_paise": q.tax_amount_paise,
        "total_amount_paise": q.total_amount_paise,
        "base_amount": _inr(q.base_amount_paise),
        "discount_amount": _inr(q.total_discount_paise),
        "coupon_discount": _inr(q.coupon_discount_paise),
        "taxable_amount": _inr(q.taxable_amount_paise),
        "cgst_amount": _inr(q.cgst_paise),
        "sgst_amount": _inr(q.sgst_paise),
        "igst_amount": _inr(q.igst_paise),
        "tax_amount": _inr(q.tax_amount_paise),
        "total_amount": _inr(q.total_amount_paise),
        "tax_rate_percent": float(q.tax_rate_percent),
        "cgst_rate_percent": float(q.cgst_rate_percent),
        "sgst_rate_percent": float(q.sgst_rate_percent),
        "igst_rate_percent": float(q.igst_rate_percent),
        "tax_treatment": q.tax_treatment,
        "place_of_supply_state_code": q.place_of_supply_state_code,
    }


async def create_checkout_order(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    user_id: Optional[uuid.UUID],
    actor_role: Optional[str],
    actor_email: Optional[str],
    plan_id: Optional[str] = None,
    plan_code: Optional[str] = None,
    billing_cycle: str = "monthly",
    employee_count: Optional[int] = None,
    coupon_code: Optional[str] = None,
    expected_amount_paise: Optional[int] = None,
    checkout_reference: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    apply_proration: bool = False,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a server-authoritative checkout session, Razorpay order, and pending ledger rows."""
    if not settings.BILLING_ENABLED:
        raise AppException(message="Billing is currently disabled.", status_code=503, code="BILLING_DISABLED")

    mode = _active_mode()
    company = (await session.execute(select(Company).where(Company.id == company_id).with_for_update())).scalar_one_or_none()
    if company is None:
        raise AppException(message="Organization not found.", status_code=404, code="COMPANY_NOT_FOUND")

    quote = await calculate_authoritative_quote(
        session,
        company=company,
        plan_id=plan_id,
        plan_code=plan_code,
        billing_cycle=billing_cycle,
        employee_count=employee_count,
        coupon_code=coupon_code,
        apply_proration=apply_proration,
        gateway_mode=mode,
    )
    if expected_amount_paise is not None and int(expected_amount_paise) != quote.total_amount_paise:
        raise AppException(
            message="Pricing has changed. Please review the updated total before paying.",
            status_code=409,
            code="PRICE_CHANGED",
        )

    raw_idem = (idempotency_key or checkout_reference or "").strip()
    if len(raw_idem) > 120:
        raise AppException(message="Invalid idempotency key.", status_code=400, code="INVALID_KEY")
    if raw_idem:
        existing_session = (
            await session.execute(
                select(BillingCheckoutSession).where(
                    BillingCheckoutSession.company_id == company_id,
                    or_(
                        BillingCheckoutSession.checkout_reference == raw_idem,
                        BillingCheckoutSession.idempotency_key == raw_idem,
                    ),
                )
            )
        ).scalar_one_or_none()
        if existing_session is not None:
            if existing_session.status == CheckoutSessionStatus.COMPLETED.value:
                raise AppException(message="This checkout session has already been paid.", status_code=409, code="ORDER_ALREADY_PAID")
            if existing_session.status in {CheckoutSessionStatus.EXPIRED.value, CheckoutSessionStatus.CANCELLED.value}:
                raise AppException(message="This checkout session has expired or was cancelled. Start a new checkout.", status_code=409, code="CHECKOUT_SESSION_EXPIRED")
            now = datetime.now(timezone.utc)
            if existing_session.expires_at <= now:
                raise AppException(message="Checkout session expired. Please initiate a new checkout.", status_code=409, code="CHECKOUT_SESSION_EXPIRED")
            if (
                existing_session.plan_id != quote.plan.id
                or existing_session.billing_cycle != quote.billing_cycle
                or existing_session.employee_count != quote.employee_count
                or existing_session.total_amount_paise != quote.total_amount_paise
                or existing_session.coupon_id != (quote.coupon.id if quote.coupon else None)
                or existing_session.plan_price_id != quote.price.id
                or existing_session.gateway_mode != mode
            ):
                raise AppException(message="Idempotency key already used for a different checkout configuration.", status_code=409, code="IDEMPOTENCY_KEY_CONFLICT")
            order_row = (
                await session.execute(select(BillingOrder).where(BillingOrder.checkout_session_id == existing_session.id))
            ).scalar_one_or_none()
            payment_row = (
                await session.execute(select(BillingPayment).where(BillingPayment.checkout_session_id == existing_session.id))
            ).scalar_one_or_none()
            if payment_row and payment_row.status == "AUTHORIZED":
                raise AppException(message="Payment awaiting confirmation.", status_code=409, code="CHECKOUT_PENDING")
            if order_row and payment_row:
                return _serialize_checkout_order_response(existing_session, order_row, payment_row, quote.plan, company)

    policy = await get_platform_policy(session)
    unresolved = await find_pending_checkout(session, company_id, mode)
    if unresolved:
        raise AppException(message="Check the pending payment before starting a new checkout.", status_code=409, code="CHECKOUT_PENDING")
    current = await session.scalar(select(BillingSubscription).where(
        BillingSubscription.company_id == company_id, BillingSubscription.gateway_mode == mode,
        BillingSubscription.status == "ACTIVE"))
    if current and current.current_period_end and current.current_period_end > datetime.now(timezone.utc):
        if current.razorpay_subscription_id:
            raise AppException(message="Manage the existing mandate first.", status_code=409, code="ACTIVE_MANDATE")
        if (current.plan_id == quote.plan.id and current.billing_cycle == quote.billing_cycle
                and current.seat_limit == quote.employee_count and not current.pending_plan_id and not current.cancel_at_period_end
                and (current.metadata_json or {}).get("pricing_version", str(quote.price.id)) == str(quote.price.id)
                and current.current_period_end > datetime.now(timezone.utc) + timedelta(days=7)):
            raise AppException(message="Already subscribed. Manual renewal opens seven days before expiry.", status_code=409, code="ALREADY_SUBSCRIBED")
    usage = await sync_company_usage(session, company_id)
    if usage.active_employees_count > quote.employee_count:
        raise AppException(message="Seats below active employee count.", status_code=409, code="SEAT_COUNT_BELOW_USAGE")
    ttl_mins = int(policy.checkout_session_ttl_minutes or settings.BILLING_CHECKOUT_SESSION_TTL_MINUTES)
    now = datetime.now(timezone.utc)
    session_uuid = uuid.uuid4()
    chk_ref = raw_idem or f"chk_{session_uuid.hex}"
    receipt = razorpay_service.sanitize_receipt(f"rcpt_{session_uuid.hex[:16]}")
    pricing_snap = serialize_quote(quote)
    tax_snap = {
        "cgst_paise": quote.cgst_paise,
        "sgst_paise": quote.sgst_paise,
        "igst_paise": quote.igst_paise,
        "tax_paise": quote.tax_amount_paise,
        "cgst_rate_percent": float(quote.cgst_rate_percent),
        "sgst_rate_percent": float(quote.sgst_rate_percent),
        "igst_rate_percent": float(quote.igst_rate_percent),
        "tax_treatment": quote.tax_treatment,
        "place_of_supply_state_code": quote.place_of_supply_state_code,
    }

    notes = {
        "checkout_session_id": str(session_uuid),
        "company_id": str(company_id),
        "company_name": company.name[:80],
        "plan_id": quote.plan.legacy_plan_id,
        "plan_code": quote.plan.code,
        "billing_cycle": quote.billing_cycle,
        "employee_count": str(quote.employee_count),
        "checkout_reference": chk_ref,
    }
    chk_session = BillingCheckoutSession(
        id=session_uuid,
        company_id=company_id,
        user_id=user_id,
        plan_id=quote.plan.id,
        plan_price_id=quote.price.id,
        coupon_id=quote.coupon.id if quote.coupon else None,
        gateway_mode=mode,
        checkout_mode="order",
        checkout_reference=chk_ref,
        idempotency_key=raw_idem or None,
        billing_cycle=quote.billing_cycle,
        employee_count=quote.employee_count,
        currency=quote.currency,
        base_amount_paise=quote.base_amount_paise,
        discount_amount_paise=quote.annual_discount_paise + quote.proration_credit_paise,
        coupon_discount_paise=quote.coupon_discount_paise,
        taxable_amount_paise=quote.taxable_amount_paise,
        cgst_paise=quote.cgst_paise,
        sgst_paise=quote.sgst_paise,
        igst_paise=quote.igst_paise,
        tax_amount_paise=quote.tax_amount_paise,
        total_amount_paise=quote.total_amount_paise,
        pricing_snapshot_json=pricing_snap,
        tax_snapshot_json=tax_snap,
        status=CheckoutSessionStatus.OPEN.value,
        expires_at=now + timedelta(minutes=ttl_mins),
    )
    session.add(chk_session)
    await session.flush()

    if quote.coupon is not None:
        session.add(
            BillingCouponRedemption(
                coupon_id=quote.coupon.id,
                company_id=company_id,
                checkout_session_id=chk_session.id,
                discount_paise=quote.coupon_discount_paise,
                status="reserved",
            )
        )

    # Commit the unique intent before the only gateway POST. A crash leaves a recoverable receipt.
    await session.commit()
    try:
        rzp_order = await razorpay_service.create_order_async(
            amount_paise=chk_session.total_amount_paise, currency=chk_session.currency, receipt=receipt, notes=notes)
    except AppException as exc:
        # Cleanly close the session on deterministic pre-order / auth / validation rejections so the
        # organization is not blocked behind an unrecoverable OPEN session for 30 minutes.
        if exc.status_code != status.HTTP_504_GATEWAY_TIMEOUT:
            locked = await session.get(BillingCheckoutSession, session_uuid, with_for_update=True, populate_existing=True)
            if locked and locked.status == CheckoutSessionStatus.OPEN.value and not locked.razorpay_order_id:
                locked.status = CheckoutSessionStatus.FAILED.value
                locked.failure_reason = exc.message
                await session.commit()
        raise
    return await attach_order(
        session,
        session_uuid,
        rzp_order,
        user_id,
        actor_role,
        actor_email,
        ip_address=ip_address,
        user_agent=user_agent,
    )


async def find_pending_checkout(session, company_id, mode):
    return await session.scalar(select(BillingCheckoutSession).where(
        BillingCheckoutSession.company_id == company_id,
        BillingCheckoutSession.gateway_mode == mode,
        BillingCheckoutSession.checkout_mode == "order",
        BillingCheckoutSession.status.in_(["OPEN", "ORDER_CREATED", "PENDING_VERIFICATION"]),
    ).order_by(BillingCheckoutSession.created_at.desc()).limit(1))


async def cancel_pending_checkout(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    session_id: uuid.UUID,
    actor_user_id: Optional[uuid.UUID] = None,
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> BillingCheckoutSession:
    """Safely cancel an unpaid OPEN or ORDER_CREATED checkout session after checking Razorpay."""
    chk = (
        await session.execute(
            select(BillingCheckoutSession)
            .where(
                BillingCheckoutSession.id == session_id,
                BillingCheckoutSession.company_id == company_id,
                BillingCheckoutSession.gateway_mode == _active_mode(),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if chk is None:
        raise AppException(message="Checkout session not found.", status_code=status.HTTP_404_NOT_FOUND, code="CHECKOUT_SESSION_NOT_FOUND")
    if chk.status == CheckoutSessionStatus.COMPLETED.value:
        raise AppException(message="Completed checkout cannot be cancelled.", status_code=status.HTTP_409_CONFLICT, code="ORDER_ALREADY_PAID")
    if chk.status in {CheckoutSessionStatus.CANCELLED.value, CheckoutSessionStatus.EXPIRED.value, CheckoutSessionStatus.FAILED.value}:
        return chk

    if chk.status == CheckoutSessionStatus.OPEN.value and not chk.razorpay_order_id:
        recovered = await recover_open_order(session, chk)
        if recovered:
            await session.refresh(chk)

    payment = (
        await session.execute(
            select(BillingPayment)
            .where(BillingPayment.checkout_session_id == chk.id, BillingPayment.company_id == company_id)
            .order_by(BillingPayment.created_at.desc())
            .with_for_update()
        )
    ).scalars().first()

    if payment and payment.status in {
        BillingPaymentStatus.CAPTURED.value,
        BillingPaymentStatus.PARTIALLY_REFUNDED.value,
        BillingPaymentStatus.REFUNDED.value,
        BillingPaymentStatus.AUTHORIZED.value,
    }:
        raise AppException(
            message="Payment is already authorized or captured; cannot cancel this checkout.",
            status_code=status.HTTP_409_CONFLICT,
            code="CHECKOUT_PAYMENT_IN_FLIGHT",
        )

    if chk.razorpay_order_id:
        order_payments = await razorpay_service.fetch_order_payments_async(chk.razorpay_order_id)
        if any(p.get("status") in {"captured", "authorized"} for p in order_payments):
            raise AppException(
                message="Gateway shows an authorized or captured payment for this order. Refresh status instead of cancelling.",
                status_code=status.HTTP_409_CONFLICT,
                code="CHECKOUT_PAYMENT_IN_FLIGHT",
            )

    chk.status = CheckoutSessionStatus.CANCELLED.value
    chk.failure_reason = "Discarded by HR Admin before payment."
    if payment and payment.status == BillingPaymentStatus.CREATED.value:
        payment.status = BillingPaymentStatus.FAILED.value
        payment.failure_reason = chk.failure_reason

    await record_billing_audit(
        session,
        company_id=company_id,
        action="CHECKOUT_CANCELLED",
        resource_type="billing_checkout_session",
        resource_id=str(chk.id),
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        after_state={"razorpay_order_id": chk.razorpay_order_id, "status": chk.status},
        gateway_mode=chk.gateway_mode,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await session.commit()
    return chk


async def recover_open_order(session, chk):
    receipt = f"rcpt_{chk.id.hex[:16]}"
    async with razorpay_service._build_async_client() as client:
        _, order = await razorpay_service._reconcile_order_by_receipt_async(
            client, receipt=receipt, amount_paise=chk.total_amount_paise, currency=chk.currency)
    if order:
        await attach_order(session, chk.id, order, chk.user_id, "recovery", None)
        return True
    return False


async def attach_order(
    session: AsyncSession,
    session_uuid: uuid.UUID,
    rzp_order: Dict[str, Any],
    user_id: Optional[uuid.UUID],
    actor_role: Optional[str],
    actor_email: Optional[str],
    *,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
):
    chk_session = await session.get(BillingCheckoutSession, session_uuid, with_for_update=True, populate_existing=True)
    company_id, mode = chk_session.company_id, chk_session.gateway_mode
    company = await session.get(Company, company_id)
    plan = await session.get(BillingPlan, chk_session.plan_id)
    receipt = f"rcpt_{session_uuid.hex[:16]}"
    rzp_order_id = str(rzp_order.get("id") or "").strip()
    if (not rzp_order_id.startswith("order_") or mode != _active_mode()
            or rzp_order.get("receipt") != receipt
            or rzp_order.get("amount") != chk_session.total_amount_paise
            or str(rzp_order.get("currency") or "").upper() != chk_session.currency):
        raise AppException(message="Payment gateway returned an invalid order.", status_code=502, code="RAZORPAY_INVALID_RESPONSE")
    if chk_session.razorpay_order_id:
        if chk_session.razorpay_order_id != rzp_order_id or chk_session.status != "ORDER_CREATED":
            raise AppException(message="Order needs review.", status_code=409, code="CHECKOUT_CONFLICT")
        order_row = await session.scalar(select(BillingOrder).where(BillingOrder.checkout_session_id == session_uuid))
        payment_row = await session.scalar(select(BillingPayment).where(BillingPayment.checkout_session_id == session_uuid))
        return _serialize_checkout_order_response(chk_session, order_row, payment_row, plan, company)
    chk_session.status = "ORDER_CREATED"
    chk_session.razorpay_order_id = rzp_order_id
    order_row = BillingOrder(
        company_id=company_id,
        checkout_session_id=chk_session.id,
        gateway_mode=mode,
        razorpay_order_id=rzp_order_id,
        receipt=receipt,
        amount_paise=chk_session.total_amount_paise,
        amount_paid_paise=0,
        amount_due_paise=chk_session.total_amount_paise,
        currency=chk_session.currency,
        status="created",
        pricing_snapshot_json=chk_session.pricing_snapshot_json,
        provider_payload_json=rzp_order,
    )
    session.add(order_row)
    await session.flush()

    payment_row = BillingPayment(
        company_id=company_id,
        order_id=order_row.id,
        checkout_session_id=chk_session.id,
        gateway_mode=mode,
        razorpay_order_id=rzp_order_id,
        status=BillingPaymentStatus.CREATED.value,
        amount_paise=chk_session.total_amount_paise,
        currency=chk_session.currency,
    )
    session.add(payment_row)

    await record_billing_audit(
        session,
        company_id=company_id,
        action="CHECKOUT_ORDER_CREATED",
        resource_type="billing_order",
        resource_id=str(order_row.id),
        actor_user_id=user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        after_state={"razorpay_order_id": rzp_order_id, "amount_paise": chk_session.total_amount_paise, "plan_code": plan.code},
        gateway_mode=mode,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await session.commit()
    return _serialize_checkout_order_response(chk_session, order_row, payment_row, plan, company)


def _serialize_checkout_order_response(
    chk_session: BillingCheckoutSession,
    order_row: BillingOrder,
    payment_row: BillingPayment,
    plan: BillingPlan,
    company: Company,
) -> Dict[str, Any]:
    snap = chk_session.pricing_snapshot_json or {}
    return {
        "session_id": str(chk_session.id),
        "checkout_session_id": str(chk_session.id),
        "payment_id": str(payment_row.id),
        "order_id": order_row.razorpay_order_id,
        "razorpay_order_id": order_row.razorpay_order_id,
        "key_id": razorpay_service.key_id,
        "razorpay_key_id": razorpay_service.key_id,
        "gateway_mode": chk_session.gateway_mode,
        "checkout_mode": chk_session.checkout_mode,
        "amount": chk_session.total_amount_paise,
        "amount_paise": chk_session.total_amount_paise,
        "final_amount": snap.get("total_amount", chk_session.total_amount_paise / 100),
        "subtotal": snap.get("taxable_amount", chk_session.taxable_amount_paise / 100),
        "tax_amount": snap.get("tax_amount", chk_session.tax_amount_paise / 100),
        "discount_amount": snap.get("discount_amount", chk_session.discount_amount_paise / 100),
        "currency": chk_session.currency,
        "plan_id": plan.legacy_plan_id,
        "plan_code": plan.code,
        "plan_name": plan.name,
        "billing_cycle": chk_session.billing_cycle,
        "employee_count": chk_session.employee_count,
        "receipt": order_row.receipt,
        "checkout_reference": chk_session.checkout_reference,
        "status": "CREATED" if order_row.status == "created" else order_row.status.upper(),
        "session_status": chk_session.status,
        "expires_at": chk_session.expires_at.isoformat() if chk_session.expires_at else None,
        "pricing": snap,
        "prefill": {
            "name": company.name,
        },
        "notes": {
            "checkout_session_id": str(chk_session.id),
            "plan_code": plan.code,
        },
    }


async def activate_subscription_after_capture(
    session: AsyncSession,
    *,
    company: Company,
    payment: BillingPayment,
    plan: BillingPlan,
    billing_cycle: str,
    seat_limit: int,
    source: str,
    actor_user_id: Optional[uuid.UUID] = None,
    pricing_snapshot: Optional[Dict[str, Any]] = None,
    tax_snapshot: Optional[Dict[str, Any]] = None,
    razorpay_subscription_id: Optional[str] = None,
    event_time: Any = None,
) -> Tuple[BillingSubscription, BillingInvoice]:
    """Atomically activate/renew BillingSubscription, legacy Subscription/Company, Invoice & Entitlements."""
    now = datetime.now(timezone.utc)
    cycle = _normalize_cycle(billing_cycle)
    days = _cycle_days(cycle)

    sub = (
        await session.execute(
            select(BillingSubscription)
            .where(
                BillingSubscription.company_id == company.id,
                BillingSubscription.gateway_mode == payment.gateway_mode,
                BillingSubscription.status.notin_([BillingSubscriptionStatus.CANCELLED.value, BillingSubscriptionStatus.EXPIRED.value]),
            )
            .with_for_update()
            .execution_options(bypass_tenant=True, populate_existing=True)
        )
    ).scalar_one_or_none()

    # Determine period start/end (if renewing early before current_period_end, extend from period end)
    if (
        sub is not None
        and sub.status == BillingSubscriptionStatus.ACTIVE.value
        and sub.plan_id == plan.id
        and sub.billing_cycle == cycle and sub.seat_limit == seat_limit
        and sub.current_period_end
        and sub.current_period_end > now
    ):
        period_start = sub.current_period_end
        period_end = period_start + timedelta(days=days)
        event_type = "subscription.renewed"
    else:
        period_start = now
        period_end = now + timedelta(days=days)
        event_type = "subscription.activated"

    mrr_paise = payment.amount_paise // (12 if cycle == "yearly" else 1)
    arr_paise = mrr_paise * 12
    included = int(plan.included_employees or 50)
    extra = max(0, seat_limit - included)

    if sub is None:
        sub = BillingSubscription(
            company_id=company.id,
            plan_id=plan.id,
            gateway_mode=payment.gateway_mode,
            billing_mode="razorpay_recurring" if razorpay_subscription_id else "one_time_order",
            razorpay_subscription_id=razorpay_subscription_id,
            status=BillingSubscriptionStatus.ACTIVE.value,
            billing_cycle=cycle,
            seat_limit=seat_limit,
            included_employees=included,
            extra_employees=extra,
            currency=payment.currency,
            unit_amount_paise=payment.amount_paise,
            mrr_paise=mrr_paise,
            arr_paise=arr_paise,
            current_period_start=period_start,
            current_period_end=period_end,
            next_billing_at=period_end,
            cancel_at_period_end=False,
        )
        session.add(sub)
        await session.flush()
        session.add(
            BillingSubscriptionEvent(
                subscription_id=sub.id,
                company_id=company.id,
                event_type=event_type,
                from_status=None,
                to_status=BillingSubscriptionStatus.ACTIVE.value,
                actor_user_id=actor_user_id,
                source=source,
                payload_json={"payment_id": str(payment.id), "razorpay_payment_id": payment.razorpay_payment_id},
            )
        )
    else:
        sub.plan_id = plan.id
        sub.billing_cycle = cycle
        sub.seat_limit = seat_limit
        sub.included_employees = included
        sub.extra_employees = extra
        sub.currency = payment.currency
        sub.unit_amount_paise = payment.amount_paise
        sub.mrr_paise = mrr_paise
        sub.arr_paise = arr_paise
        sub.current_period_start = period_start
        sub.current_period_end = period_end
        sub.next_billing_at = period_end
        sub.grace_period_ends_at = None
        sub.cancel_at_period_end = False
        sub.cancelled_at = None
        sub.pending_plan_id = None
        sub.pending_billing_cycle = None
        sub.pending_seat_limit = None
        if razorpay_subscription_id:
            sub.razorpay_subscription_id = razorpay_subscription_id
            sub.billing_mode = "razorpay_recurring"
        await _transition_subscription(
            session,
            sub,
            to_status=BillingSubscriptionStatus.ACTIVE.value,
            event_type=event_type,
            source=source,
            actor_user_id=actor_user_id,
            payload={"payment_id": str(payment.id), "razorpay_payment_id": payment.razorpay_payment_id},
            force=True,
        )

    sub.metadata_json = {**(sub.metadata_json or {}), "pricing_version": (pricing_snapshot or {}).get("pricing_version"),
                         "taxable_paise": (pricing_snapshot or {}).get("taxable_amount_paise", 0)}
    payment.subscription_id = sub.id

    # Replace active subscription items snapshot
    existing_items = (
        await session.execute(select(BillingSubscriptionItem).where(BillingSubscriptionItem.subscription_id == sub.id))
    ).scalars().all()
    for it in existing_items:
        if it.effective_to is None or it.effective_to > period_start:
            it.effective_to = max(it.effective_from, period_start)
    session.add(
        BillingSubscriptionItem(
            subscription_id=sub.id,
            company_id=company.id,
            item_type="base_plan",
            description=f"{plan.name} ({cycle})",
            quantity=1,
            unit_amount_paise=payment.amount_paise,
            total_amount_paise=payment.amount_paise,
            currency=payment.currency,
            effective_from=period_start,
            effective_to=period_end,
        )
    )

    # Create authoritative tax invoice (idempotent per payment.id)
    invoice = await ensure_invoice_for_payment(
        session,
        payment=payment,
        company=company,
        subscription=sub,
        pricing_snapshot=pricing_snapshot,
        tax_snapshot=tax_snapshot,
        period_start=period_start,
        period_end=period_end,
    )

    # Sync legacy Subscription table & Company.hr_settings["billing"] for backward compatibility
    legacy_sub = (
        await session.execute(
            select(Subscription).where(Subscription.company_id == company.id).order_by(Subscription.updated_at.desc()).limit(1).execution_options(bypass_tenant=True)
        )
    ).scalar_one_or_none()
    mrr_inr = float((Decimal(mrr_paise) / Decimal("100")).quantize(Decimal("0.01")))
    total_inr = float((Decimal(payment.amount_paise) / Decimal("100")).quantize(Decimal("0.01")))
    if legacy_sub is None:
        legacy_sub = Subscription(
            company_id=company.id,
            plan=plan.name,
            access_status="ACTIVE",
            access_type="FULL",
            payment_status="PAID",
            access_source="RAZORPAY_PAYMENT",
            access_granted_by="System (Razorpay)",
            access_granted_at=now,
            access_expires_at=period_end,
            mrr=mrr_inr,
        )
        session.add(legacy_sub)
    else:
        legacy_sub.plan = plan.name
        legacy_sub.access_status = "ACTIVE"
        legacy_sub.access_type = "FULL"
        legacy_sub.payment_status = "PAID"
        legacy_sub.access_source = "RAZORPAY_PAYMENT"
        legacy_sub.access_granted_by = "System (Razorpay)"
        legacy_sub.access_granted_at = now
        legacy_sub.access_expires_at = period_end
        legacy_sub.mrr = mrr_inr

    hs = dict(company.hr_settings or {})
    b_dict = dict(hs.get("billing") or {})
    b_dict["currentPlan"] = plan.name
    b_dict["planCode"] = plan.code
    b_dict["billingCycle"] = cycle
    b_dict["seats"] = seat_limit
    b_dict["nextBillingDate"] = period_end.strftime("%Y-%m-%d")
    invoices_list = list(b_dict.get("invoices") or [])
    if not any(inv.get("id") == invoice.invoice_number or inv.get("razorpay_payment_id") == payment.razorpay_payment_id for inv in invoices_list):
        invoices_list.insert(
            0,
            {
                "id": str(invoice.id),
                "invoice_number": invoice.invoice_number,
                "status": "paid",
                "amount": total_inr,
                "currency": invoice.currency,
                "plan_name": plan.name,
                "employee_count": seat_limit,
                "razorpay_payment_id": payment.razorpay_payment_id,
                "razorpay_order_id": payment.razorpay_order_id,
                "invoice_date": invoice.issued_at.isoformat(),
                "paid_at": (invoice.paid_at or now).isoformat(),
                "pdf_url": f"/api/v1/billing/invoices/{invoice.id}/download",
            },
        )
    b_dict["invoices"] = invoices_list
    b_dict["subscription"] = {
        "subscription_id": str(sub.id),
        "plan_name": plan.name,
        "plan_code": plan.code,
        "status": sub.status.lower(),
        "billing_cycle": cycle,
        "price": total_inr,
        "currency": payment.currency,
        "start_date": period_start.isoformat(),
        "current_period_start": period_start.isoformat(),
        "current_period_end": period_end.isoformat(),
        "next_billing_date": period_end.strftime("%Y-%m-%d"),
        "cancel_at_period_end": False,
        "total_seats": seat_limit,
        "employee_limit": seat_limit,
        "features": list(plan.features_json or []),
    }
    hs["billing"] = b_dict
    company.hr_settings = hs
    flag_modified(company, "hr_settings")

    await sync_company_entitlements(session, company.id, gateway_mode=payment.gateway_mode)
    await sync_company_usage(session, company.id)
    return sub, invoice


async def finalize_captured_payment(
    session: AsyncSession,
    *,
    payment: BillingPayment,
    provider_payment: Dict[str, Any],
    source: str,
    razorpay_signature: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    event_time: Any = None,
) -> Tuple[bool, BillingPayment, Optional[BillingSubscription], Optional[BillingInvoice]]:
    """Idempotently credit a captured Razorpay payment and activate entitlements."""
    payment = await session.get(BillingPayment, payment.id, with_for_update=True, populate_existing=True)
    pid = str(provider_payment.get("id") or "")
    issue = _validate_provider_payment_for_ledger(payment, provider_payment, pid)
    if (issue or not pid.startswith("pay_") or payment.gateway_mode != _active_mode()
            or (payment.razorpay_payment_id and payment.razorpay_payment_id != pid and payment.status != "FAILED")
            or (payment.razorpay_subscription_id and provider_payment.get("subscription_id") != payment.razorpay_subscription_id)):
        raise AppException(message=issue or "Payment identity mismatch.", status_code=409, code="PAYMENT_VERIFICATION_MISMATCH")
    if payment.status in {
        BillingPaymentStatus.CAPTURED.value,
        BillingPaymentStatus.PARTIALLY_REFUNDED.value,
        BillingPaymentStatus.REFUNDED.value,
    }:
        sub = await session.get(BillingSubscription, payment.subscription_id) if payment.subscription_id else None
        inv = (
            await session.execute(select(BillingInvoice).where(BillingInvoice.payment_id == payment.id))
        ).scalar_one_or_none()
        return False, payment, sub, inv

    company = (
        await session.execute(
            select(Company)
            .where(Company.id == payment.company_id)
            .with_for_update()
            .execution_options(bypass_tenant=True, populate_existing=True)
        )
    ).scalar_one_or_none()
    if company is None:
        raise AppException(message="Organization no longer exists.", status_code=409, code="COMPANY_NOT_FOUND")

    chk_session = (
        await session.execute(
            select(BillingCheckoutSession)
            .where(BillingCheckoutSession.id == payment.checkout_session_id)
            .with_for_update()
            .execution_options(bypass_tenant=True, populate_existing=True)
        )
    ).scalar_one_or_none() if payment.checkout_session_id else None

    order_row = (
        await session.execute(
            select(BillingOrder)
            .where(BillingOrder.id == payment.order_id)
            .with_for_update()
            .execution_options(bypass_tenant=True, populate_existing=True)
        )
    ).scalar_one_or_none() if payment.order_id else None

    if not chk_session or chk_session.company_id != payment.company_id or chk_session.gateway_mode != payment.gateway_mode or (
        chk_session.total_amount_paise != payment.amount_paise or chk_session.currency != payment.currency
        or chk_session.razorpay_order_id != (None if payment.razorpay_subscription_id else payment.razorpay_order_id)
    ):
        raise AppException(message="Checkout evidence missing or inconsistent.", status_code=409, code="CHECKOUT_MISMATCH")

    rzp_payment_id = str(provider_payment.get("id") or "")
    payment.razorpay_payment_id = rzp_payment_id
    if razorpay_signature:
        payment.razorpay_signature = razorpay_signature
    payment.status = BillingPaymentStatus.CAPTURED.value
    payment.method = provider_payment.get("method")
    payment.method_details_json = razorpay_service.sanitize_payment_method_details(provider_payment)
    if provider_payment.get("fee") is not None:
        payment.fee_paise = int(provider_payment.get("fee") or 0)
    if provider_payment.get("tax") is not None:
        payment.tax_on_fee_paise = int(provider_payment.get("tax") or 0)
    if payment.fee_paise is not None:
        payment.net_settlement_paise = max(0, payment.amount_paise - payment.fee_paise)
    payment.failure_code = None
    payment.failure_reason = None
    payment.captured_at = datetime.now(timezone.utc)
    payment.verified_via = source
    payment.provider_payload_json = provider_payment

    if order_row is not None:
        order_row.status = "paid"
        order_row.amount_paid_paise = payment.amount_paise
        order_row.amount_due_paise = 0

    if chk_session is not None:
        chk_session.status = CheckoutSessionStatus.COMPLETED.value
        chk_session.completed_at = datetime.now(timezone.utc)
        plan = await session.get(BillingPlan, chk_session.plan_id)
        cycle = chk_session.billing_cycle
        seat_limit = chk_session.employee_count
        pricing_snap = chk_session.pricing_snapshot_json
        tax_snap = chk_session.tax_snapshot_json

        # Redeem reserved coupon atomically
        if chk_session.coupon_id:
            redemption = (
                await session.execute(
                    select(BillingCouponRedemption).where(
                        BillingCouponRedemption.coupon_id == chk_session.coupon_id,
                        BillingCouponRedemption.checkout_session_id == chk_session.id,
                    )
                )
            ).scalar_one_or_none()
            if redemption and redemption.status != "redeemed":
                coupon = (
                    await session.execute(
                        select(BillingCoupon).where(BillingCoupon.id == chk_session.coupon_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if coupon:
                    coupon.redemption_count = int(coupon.redemption_count or 0) + 1
                redemption.status = "redeemed"
                redemption.payment_id = payment.id
                redemption.redeemed_at = datetime.now(timezone.utc)
    assert plan is not None
    sub, invoice = await activate_subscription_after_capture(
        session,
        company=company,
        payment=payment,
        plan=plan,
        billing_cycle=cycle,
        seat_limit=seat_limit,
        source=source,
        actor_user_id=actor_user_id,
        pricing_snapshot=pricing_snap,
        tax_snapshot=tax_snap,
        razorpay_subscription_id=payment.razorpay_subscription_id,
        event_time=event_time,
    )

    await record_billing_audit(
        session,
        company_id=company.id,
        action="PAYMENT_CAPTURED",
        resource_type="billing_payment",
        resource_id=str(payment.id),
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        after_state={
            "razorpay_payment_id": rzp_payment_id,
            "amount_paise": payment.amount_paise,
            "invoice_number": invoice.invoice_number,
            "subscription_id": str(sub.id),
            "source": source,
        },
        gateway_mode=payment.gateway_mode,
        ip_address=ip_address,
        user_agent=user_agent,
    )

    # Dispatch notifications (never fails financial transaction)
    await send_billing_email(
        session,
        company_id=company.id,
        event_type="payment_successful",
        dedupe_key=f"payment_successful:{payment.id}",
        context={
            "amount_formatted": format_inr(payment.amount_paise),
            "plan_name": plan.name,
            "payment_reference": rzp_payment_id,
            "order_reference": payment.razorpay_order_id or "-",
        },
        gateway_mode=payment.gateway_mode,
    )
    await send_billing_email(
        session,
        company_id=company.id,
        event_type="subscription_activated",
        dedupe_key=f"subscription_activated:{sub.id}:{payment.id}",
        context={
            "plan_name": plan.name,
            "billing_cycle": cycle.capitalize(),
            "seat_limit": seat_limit,
            "next_billing_date": sub.next_billing_at.strftime("%Y-%m-%d") if sub.next_billing_at else "-",
        },
        gateway_mode=payment.gateway_mode,
    )
    await send_billing_email(
        session,
        company_id=company.id,
        event_type="invoice_generated",
        dedupe_key=f"invoice_generated:{invoice.id}",
        context={
            "invoice_number": invoice.invoice_number,
            "amount_formatted": format_inr(invoice.total_paise),
            "tax_treatment": invoice.tax_treatment,
        },
        gateway_mode=payment.gateway_mode,
    )

    return True, payment, sub, invoice


async def verify_checkout_payment(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    razorpay_order_id: str,
    razorpay_payment_id: str,
    razorpay_signature: str,
    actor_user_id: Optional[uuid.UUID] = None,
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    auto_capture_authorized: bool = False,
) -> Dict[str, Any]:
    """Cryptographically verify order payment signature + live Razorpay payment state."""
    payment = (
        await session.execute(
            select(BillingPayment)
            .where(BillingPayment.razorpay_order_id == razorpay_order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if payment is None:
        raise AppException(message="Payment order not found.", status_code=404, code="PAYMENT_NOT_FOUND")
    if payment.company_id != company_id or payment.gateway_mode != _active_mode():
        raise AppException(message="This order does not belong to your organization.", status_code=403, code="CROSS_TENANT_ACCESS_DENIED")

    if not razorpay_service.verify_payment_signature(
        razorpay_order_id=payment.razorpay_order_id or "",
        razorpay_payment_id=razorpay_payment_id,
        razorpay_signature=razorpay_signature,
    ):
        session.add(
            BillingPaymentAttempt(
                company_id=company_id,
                checkout_session_id=payment.checkout_session_id,
                order_id=payment.order_id,
                payment_id=payment.id,
                status="SIGNATURE_INVALID",
                error_code="INVALID_SIGNATURE",
                error_description="HMAC-SHA256 signature verification failed.",
                source="verify_api",
            )
        )
        await record_billing_audit(
            session,
            company_id=company_id,
            action="PAYMENT_VERIFICATION_FAILED",
            resource_type="billing_payment",
            resource_id=str(payment.id),
            actor_user_id=actor_user_id,
            actor_role=actor_role,
            actor_email=actor_email,
            after_state={"razorpay_order_id": razorpay_order_id, "razorpay_payment_id": razorpay_payment_id, "reason": "INVALID_SIGNATURE"},
            gateway_mode=payment.gateway_mode,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await session.commit()
        raise AppException(message="Payment verification failed: Invalid signature.", status_code=400, code="INVALID_PAYMENT_SIGNATURE")

    if payment.status != "FAILED" and payment.razorpay_payment_id and payment.razorpay_payment_id != razorpay_payment_id:
        raise AppException(message="Order is already associated with another payment ID.", status_code=409, code="PAYMENT_ORDER_CONFLICT")

    # Replay / idempotent duplicate verification check
    if payment.status in {
        BillingPaymentStatus.CAPTURED.value,
        BillingPaymentStatus.PARTIALLY_REFUNDED.value,
        BillingPaymentStatus.REFUNDED.value,
    }:
        sub = await session.get(BillingSubscription, payment.subscription_id) if payment.subscription_id else None
        inv = (await session.execute(select(BillingInvoice).where(BillingInvoice.payment_id == payment.id))).scalar_one_or_none()
        return _build_verify_response(payment, sub, inv, message="Payment already verified and processed.")

    duplicate = (
        await session.execute(
            select(BillingPayment)
            .where(BillingPayment.razorpay_payment_id == razorpay_payment_id, BillingPayment.id != payment.id)
            .execution_options(bypass_tenant=True)
        )
    ).scalar_one_or_none()
    if duplicate is not None:
        raise AppException(message="Duplicate payment ID detected.", status_code=409, code="DUPLICATE_PAYMENT_ID")

    chk_session = await session.get(BillingCheckoutSession, payment.checkout_session_id) if payment.checkout_session_id else None
    if chk_session and chk_session.status in {CheckoutSessionStatus.EXPIRED.value, CheckoutSessionStatus.CANCELLED.value}:
        raise AppException(message="Checkout session is expired or cancelled.", status_code=409, code="CHECKOUT_SESSION_CLOSED")

    try:
        rzp_payment = await razorpay_service.fetch_payment_async(razorpay_payment_id)
    except Exception:
        rzp_payment = {}

    if (
        rzp_payment
        and auto_capture_authorized
        and rzp_payment.get("id") == razorpay_payment_id
        and rzp_payment.get("status") == "authorized"
        and rzp_payment.get("captured") is False
        and rzp_payment.get("order_id") == payment.razorpay_order_id
        and rzp_payment.get("amount") == payment.amount_paise
        and str(rzp_payment.get("currency") or "").upper() == payment.currency.upper()
    ):
        try:
            rzp_payment = await razorpay_service.capture_payment_async(razorpay_payment_id, payment.amount_paise, payment.currency)
        except Exception as exc:
            logger.warning("Auto-capture failed for %s: %s", razorpay_payment_id, type(exc).__name__)

    # Validate provider state
    problem = _validate_provider_payment_for_ledger(payment, rzp_payment, razorpay_payment_id)
    if problem:
        rzp_status = str(rzp_payment.get("status") or "").lower() if rzp_payment else ""
        is_hard_mismatch = any(
            marker in problem.lower()
            for marker in ("does not match", "refunded")
        )
        if rzp_status == "authorized" and not is_hard_mismatch:
            payment.status = BillingPaymentStatus.AUTHORIZED.value
            payment.razorpay_payment_id = razorpay_payment_id
            payment.authorized_at = datetime.now(timezone.utc)
        elif rzp_status == "failed" and not is_hard_mismatch:
            payment.status = BillingPaymentStatus.FAILED.value
            payment.razorpay_payment_id = razorpay_payment_id
        payment.failure_reason = problem
        session.add(
            BillingPaymentAttempt(
                company_id=company_id,
                checkout_session_id=payment.checkout_session_id,
                order_id=payment.order_id,
                payment_id=payment.id,
                status="MISMATCH" if is_hard_mismatch else payment.status,
                error_code=(
                    "PROVIDER_MISMATCH"
                    if is_hard_mismatch
                    else ("AWAITING_CAPTURE" if rzp_status == "authorized" else "PROVIDER_CONFIRMATION_PENDING")
                ),
                error_description=problem,
                source="verify_api",
                provider_payload_json=rzp_payment or None,
            )
        )
        await session.commit()
        if is_hard_mismatch:
            raise AppException(
                message=problem,
                status_code=status.HTTP_409_CONFLICT,
                code="PAYMENT_VERIFICATION_MISMATCH",
            )
        return _build_verify_response(payment, None, None, message=problem, reason=problem)

    _, payment, sub, inv = await finalize_captured_payment(
        session,
        payment=payment,
        provider_payment=rzp_payment,
        source="verify_api",
        razorpay_signature=razorpay_signature,
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    session.add(
        BillingPaymentAttempt(
            company_id=company_id,
            checkout_session_id=payment.checkout_session_id,
            order_id=payment.order_id,
            payment_id=payment.id,
            status=BillingPaymentStatus.CAPTURED.value,
            source="verify_api",
        )
    )
    await session.commit()
    return _build_verify_response(payment, sub, inv, message="Payment verified and subscription activated.")


def _validate_provider_payment_for_ledger(payment: BillingPayment, rzp_payment: Dict[str, Any], expected_payment_id: str) -> Optional[str]:
    if not rzp_payment:
        return "Provider confirmation is unavailable; payment verification pending."
    if rzp_payment.get("id") != expected_payment_id or (payment.razorpay_order_id and rzp_payment.get("order_id") != payment.razorpay_order_id):
        return "Provider payment does not match the expected order and payment IDs."
    if str(rzp_payment.get("currency") or "").upper() != payment.currency.upper():
        return "Provider payment currency does not match the order."
    amt = rzp_payment.get("amount")
    if isinstance(amt, bool) or not isinstance(amt, int) or amt != payment.amount_paise:
        return "Provider payment amount does not match the order."
    if rzp_payment.get("status") != "captured" or rzp_payment.get("captured") is not True:
        return "Payment is authorized or pending capture; subscription will activate once captured."
    if int(rzp_payment.get("amount_refunded") or 0) > 0:
        return "Provider reports payment has been refunded; reconciliation required."
    return None


def _build_verify_response(
    payment: BillingPayment,
    sub: Optional[BillingSubscription],
    inv: Optional[BillingInvoice],
    *,
    message: str,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    verified = payment.status in {
        BillingPaymentStatus.CAPTURED.value,
        BillingPaymentStatus.PARTIALLY_REFUNDED.value,
        BillingPaymentStatus.REFUNDED.value,
    }
    return {
        "verified": verified,
        "payment_id": str(payment.id),
        "transaction_id": str(payment.id),
        "order_id": payment.razorpay_order_id,
        "razorpay_order_id": payment.razorpay_order_id,
        "razorpay_payment_id": payment.razorpay_payment_id,
        "razorpay_subscription_id": payment.razorpay_subscription_id,
        "status": payment.status,
        "payment_status": payment.status,
        "amount_paise": payment.amount_paise,
        "verified_amount": round(payment.amount_paise / 100, 2) if verified else None,
        "currency": payment.currency,
        "reason": reason,
        "subscription_id": str(sub.id) if sub else None,
        "subscription_status": sub.status if sub else None,
        "plan_name": sub.plan.name if sub and getattr(sub, "plan", None) else None,
        "employee_count": sub.seat_limit if sub else None,
        "next_billing_date": sub.next_billing_at.isoformat() if sub and sub.next_billing_at else None,
        "paid_at": payment.captured_at.isoformat() if payment.captured_at else None,
        "invoice_id": str(inv.id) if inv else None,
        "invoice_number": inv.invoice_number if inv else None,
        "message": message,
    }


async def start_free_trial(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    plan_code: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> BillingSubscription:
    """Provision an organization's free trial if eligible and not previously used."""
    policy = await get_platform_policy(session)
    trial_days = int(policy.trial_days)
    if trial_days <= 0:
        raise AppException(message="Free trials are currently disabled.", status_code=400, code="TRIAL_DISABLED")

    mode = _active_mode()
    await session.execute(select(Company.id).where(Company.id == company_id).with_for_update())
    prior_sub = (
        await session.execute(
            select(BillingSubscription).where(
                BillingSubscription.company_id == company_id,
                BillingSubscription.gateway_mode == mode,
            )
        )
    ).scalars().first()
    if prior_sub is not None:
        raise AppException(message="Organization already has or previously used a subscription/trial.", status_code=409, code="TRIAL_ALREADY_USED")

    plan = await resolve_billing_plan(session, plan_code=plan_code or "free_trial")
    if not plan.is_trial_eligible:
        raise AppException(message=f"Plan '{plan.name}' is not eligible for a free trial.", status_code=400, code="PLAN_NOT_TRIAL_ELIGIBLE")

    now = datetime.now(timezone.utc)
    days = int(plan.trial_days or trial_days or TRIAL_DURATION_DAYS)
    trial_end = now + timedelta(days=days)
    trial_seat_cap = min(int(plan.included_employees or TRIAL_MAX_EMPLOYEES), TRIAL_MAX_EMPLOYEES)

    sub = BillingSubscription(
        company_id=company_id,
        plan_id=plan.id,
        gateway_mode=mode,
        billing_mode="manual_trial",
        status=BillingSubscriptionStatus.TRIALING.value,
        billing_cycle="monthly",
        seat_limit=trial_seat_cap,
        included_employees=trial_seat_cap,
        extra_employees=0,
        currency="INR",
        unit_amount_paise=0,
        mrr_paise=0,
        arr_paise=0,
        trial_starts_at=now,
        trial_ends_at=trial_end,
        current_period_start=now,
        current_period_end=trial_end,
        next_billing_at=trial_end,
    )
    session.add(sub)
    await session.flush()
    session.add(
        BillingSubscriptionEvent(
            subscription_id=sub.id,
            company_id=company_id,
            event_type="trial.started",
            from_status=None,
            to_status=BillingSubscriptionStatus.TRIALING.value,
            actor_user_id=actor_user_id,
            source="api",
            payload_json={"trial_days": days, "trial_ends_at": trial_end.isoformat()},
        )
    )
    await sync_company_entitlements(session, company_id, gateway_mode=mode)
    await record_billing_audit(
        session,
        company_id=company_id,
        action="TRIAL_STARTED",
        resource_type="billing_subscription",
        resource_id=str(sub.id),
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        after_state={"plan_code": plan.code, "trial_days": days, "trial_ends_at": trial_end.isoformat()},
        gateway_mode=mode,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await send_billing_email(
        session,
        company_id=company_id,
        event_type="trial_started",
        dedupe_key=f"trial_started:{sub.id}",
        context={
            "trial_days": days,
            "plan_name": plan.name,
            "seat_limit": sub.seat_limit,
            "trial_ends_at": trial_end.strftime("%Y-%m-%d %H:%M UTC"),
        },
        gateway_mode=mode,
    )
    await session.commit()
    return sub


async def create_recurring_subscription(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    user_id: Optional[uuid.UUID],
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    plan_id: Optional[str] = None,
    plan_code: Optional[str] = None,
    billing_cycle: str = "monthly",
    employee_count: Optional[int] = None,
    total_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Create a Razorpay recurring subscription when enabled on merchant account."""
    policy = await get_platform_policy(session)
    if not (policy.recurring_subscriptions_enabled or settings.BILLING_RAZORPAY_SUBSCRIPTIONS_ENABLED):
        raise AppException(
            message="Recurring Razorpay Subscriptions are not enabled on this merchant configuration. Use standard checkout order flow.",
            status_code=400,
            code="RECURRING_SUBSCRIPTIONS_DISABLED",
        )

    mode = _active_mode()
    company = await session.get(Company, company_id)
    if company is None:
        raise AppException(message="Organization not found.", status_code=404, code="COMPANY_NOT_FOUND")

    quote = await calculate_authoritative_quote(
        session,
        company=company,
        plan_id=plan_id,
        plan_code=plan_code,
        billing_cycle=billing_cycle,
        employee_count=employee_count,
        gateway_mode=mode,
    )
    # Seat quantity and tax can differ even for the same catalog price.
    rzp_plan_id = None
    if not rzp_plan_id:
        rzp_plan = await razorpay_service.create_razorpay_plan_async(
            period="yearly" if quote.billing_cycle == "yearly" else "monthly",
            interval=1,
            item_name=f"{quote.plan.name} ({quote.billing_cycle})",
            amount_paise=quote.total_amount_paise,
            currency=quote.currency,
            notes={"plan_code": quote.plan.code, "gateway_mode": mode},
        )
        rzp_plan_id = str(rzp_plan.get("id") or "")
        if not rzp_plan_id.startswith("plan_"):
            raise AppException(message="Gateway failed to provision subscription plan.", status_code=502, code="RAZORPAY_PLAN_CREATE_FAILED")
        await session.flush()

    customer = await get_or_create_billing_customer(session, company=company, gateway_mode=mode)
    if not customer.razorpay_customer_id:
        rzp_cust = await razorpay_service.create_customer_async(
            name=customer.legal_name,
            email=customer.billing_email,
            contact=customer.billing_phone,
            gstin=customer.gstin,
            notes={"company_id": str(company_id)},
        )
        customer.razorpay_customer_id = rzp_cust.get("id")

    count = total_count or (10 if quote.billing_cycle == "yearly" else 120)
    rzp_sub = await razorpay_service.create_subscription_async(
        razorpay_plan_id=rzp_plan_id,
        total_count=count,
        quantity=1,
        customer_id=customer.razorpay_customer_id,
        notes={"company_id": str(company_id), "plan_code": quote.plan.code, "employee_count": str(quote.employee_count)},
    )
    rzp_sub_id = str(rzp_sub.get("id") or "")
    if not rzp_sub_id.startswith("sub_"):
        raise AppException(message="Gateway returned invalid subscription ID.", status_code=502, code="RAZORPAY_INVALID_RESPONSE")

    now = datetime.now(timezone.utc)
    chk_session = BillingCheckoutSession(
        company_id=company_id,
        user_id=user_id,
        plan_id=quote.plan.id,
        plan_price_id=quote.price.id,
        gateway_mode=mode,
        checkout_mode="subscription",
        checkout_reference=f"subchk_{uuid.uuid4().hex}",
        billing_cycle=quote.billing_cycle,
        employee_count=quote.employee_count,
        currency=quote.currency,
        base_amount_paise=quote.base_amount_paise,
        discount_amount_paise=quote.total_discount_paise,
        coupon_discount_paise=0,
        taxable_amount_paise=quote.taxable_amount_paise,
        cgst_paise=quote.cgst_paise,
        sgst_paise=quote.sgst_paise,
        igst_paise=quote.igst_paise,
        tax_amount_paise=quote.tax_amount_paise,
        total_amount_paise=quote.total_amount_paise,
        pricing_snapshot_json=serialize_quote(quote),
        tax_snapshot_json={**serialize_quote(quote), "tax_paise": quote.tax_amount_paise},
        status=CheckoutSessionStatus.SUBSCRIPTION_CREATED.value,
        razorpay_subscription_id=rzp_sub_id,
        expires_at=now + timedelta(minutes=int(policy.checkout_session_ttl_minutes or 30)),
    )
    session.add(chk_session)
    await session.flush()
    await record_billing_audit(
        session,
        company_id=company_id,
        action="RECURRING_SUBSCRIPTION_CREATED",
        resource_type="billing_checkout_session",
        resource_id=str(chk_session.id),
        actor_user_id=user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        after_state={
            "razorpay_subscription_id": rzp_sub_id,
            "plan_code": quote.plan.code,
            "billing_cycle": quote.billing_cycle,
            "employee_count": quote.employee_count,
            "total_amount_paise": quote.total_amount_paise,
        },
        gateway_mode=mode,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await session.commit()
    return {
        "session_id": str(chk_session.id),
        "razorpay_subscription_id": rzp_sub_id,
        "key_id": razorpay_service.key_id,
        "short_url": rzp_sub.get("short_url"),
        "status": rzp_sub.get("status"),
        "pricing": serialize_quote(quote),
    }


async def verify_recurring_subscription_payment(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    razorpay_payment_id: str,
    razorpay_subscription_id: str,
    razorpay_signature: str,
    actor_user_id: Optional[uuid.UUID] = None,
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify Razorpay Subscription payment using documented payment_id|subscription_id HMAC."""
    if not razorpay_service.verify_subscription_signature(
        razorpay_payment_id=razorpay_payment_id,
        razorpay_subscription_id=razorpay_subscription_id,
        razorpay_signature=razorpay_signature,
    ):
        raise AppException(message="Subscription payment verification failed: Invalid signature.", status_code=400, code="INVALID_SUBSCRIPTION_SIGNATURE")

    chk = (
        await session.execute(
            select(BillingCheckoutSession).where(
                BillingCheckoutSession.razorpay_subscription_id == razorpay_subscription_id,
                BillingCheckoutSession.company_id == company_id,
            )
        )
    ).scalar_one_or_none()
    if chk is None:
        raise AppException(message="Subscription checkout session not found for organization.", status_code=404, code="SUBSCRIPTION_SESSION_NOT_FOUND")

    rzp_sub = await razorpay_service.fetch_subscription_async(razorpay_subscription_id)
    rzp_pay = await razorpay_service.fetch_payment_async(razorpay_payment_id)

    if chk.gateway_mode != _active_mode() or rzp_sub.get("id") != razorpay_subscription_id or rzp_pay.get("id") != razorpay_payment_id or rzp_pay.get("subscription_id") != razorpay_subscription_id:
        raise AppException(message="Mandate identity mismatch.", status_code=409, code="SUBSCRIPTION_MISMATCH")
    if rzp_pay.get("status") != "captured" or rzp_pay.get("captured") is not True:
        return {"status": "PENDING", "razorpay_subscription_id": razorpay_subscription_id, "subscription_status": rzp_sub.get("status")}

    if int(rzp_pay.get("amount") or 0) != chk.total_amount_paise or str(rzp_pay.get("currency") or "").upper() != chk.currency.upper():
        raise AppException(message="Subscription payment amount or currency mismatch.", status_code=409, code="PAYMENT_AMOUNT_MISMATCH")

    existing_payment = (
        await session.execute(select(BillingPayment).where(BillingPayment.razorpay_payment_id == razorpay_payment_id))
    ).scalar_one_or_none()
    if existing_payment and (existing_payment.company_id != company_id or existing_payment.checkout_session_id != chk.id):
        raise AppException(message="Payment already linked.", status_code=409, code="DUPLICATE_PAYMENT_ID")
    if existing_payment is None:
        existing_payment = BillingPayment(
            company_id=company_id,
            checkout_session_id=chk.id,
            gateway_mode=chk.gateway_mode,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_subscription_id=razorpay_subscription_id,
            razorpay_signature=razorpay_signature,
            status=BillingPaymentStatus.CREATED.value,
            amount_paise=chk.total_amount_paise,
            currency=chk.currency,
        )
        session.add(existing_payment)
        await session.flush()

    _, payment, sub, inv = await finalize_captured_payment(
        session,
        payment=existing_payment,
        provider_payment=rzp_pay,
        source="subscription_verify_api",
        razorpay_signature=razorpay_signature,
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await session.commit()
    return _build_verify_response(payment, sub, inv, message="Recurring subscription verified and activated.")


async def change_subscription_plan(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    target_plan_code: str,
    target_billing_cycle: str,
    target_employee_count: Optional[int] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> Dict[str, Any]:
    """Handle upgrade (checkout required) or downgrade (scheduled or seat-validated)."""
    mode = _active_mode()
    sub = (
        await session.execute(
            select(BillingSubscription)
            .where(
                BillingSubscription.company_id == company_id,
                BillingSubscription.gateway_mode == mode,
                BillingSubscription.status.notin_([BillingSubscriptionStatus.CANCELLED.value, BillingSubscriptionStatus.EXPIRED.value]),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if sub is None:
        raise AppException(message="No active subscription found. Start checkout to subscribe.", status_code=404, code="SUBSCRIPTION_NOT_FOUND")

    target_plan = await resolve_billing_plan(session, plan_code=target_plan_code)
    cycle = _normalize_cycle(target_billing_cycle)
    usage = await sync_company_usage(session, company_id)
    new_seats = target_employee_count or max(int(target_plan.included_employees), usage.active_employees_count)
    if target_plan.max_employees is not None and usage.active_employees_count > int(target_plan.max_employees):
        raise AppException(
            message=f"Cannot downgrade to '{target_plan.name}': active employees ({usage.active_employees_count}) exceed plan limit ({target_plan.max_employees}).",
            status_code=409,
            code="DOWNGRADE_EXCEEDS_CURRENT_USAGE",
        )
    if new_seats < usage.active_employees_count:
        raise AppException(
            message=f"Selected seats ({new_seats}) cannot be lower than active employees ({usage.active_employees_count}).",
            status_code=400,
            code="SEAT_COUNT_BELOW_USAGE",
        )

    company = await session.get(Company, company_id)
    assert company is not None
    quote = await calculate_authoritative_quote(
        session,
        company=company,
        plan_code=target_plan.code,
        billing_cycle=cycle,
        employee_count=new_seats,
        apply_proration=True,
        gateway_mode=mode,
    )

    policy = await get_platform_policy(session)
    is_downgrade = sub.status == BillingSubscriptionStatus.ACTIVE.value and quote.total_amount_paise < sub.unit_amount_paise
    if is_downgrade:
        if not policy.allow_self_serve_downgrade:
            raise AppException(message="Self-serve downgrades are disabled; contact support.", status_code=403, code="DOWNGRADE_DISABLED")
        if policy.downgrade_timing == "end_of_cycle" and sub.current_period_end and sub.current_period_end > datetime.now(timezone.utc):
            sub.pending_plan_id = target_plan.id
            sub.pending_billing_cycle = cycle
            sub.pending_seat_limit = new_seats
            session.add(
                BillingSubscriptionEvent(
                    subscription_id=sub.id,
                    company_id=company_id,
                    event_type="subscription.downgrade_scheduled",
                    from_status=sub.status,
                    to_status=sub.status,
                    actor_user_id=actor_user_id,
                    source="api",
                    payload_json={"pending_plan_code": target_plan.code, "effective_at": sub.current_period_end.isoformat(), "seat_limit": new_seats},
                )
            )
            await record_billing_audit(
                session,
                company_id=company_id,
                action="SUBSCRIPTION_DOWNGRADE_SCHEDULED",
                resource_type="billing_subscription",
                resource_id=str(sub.id),
                actor_user_id=actor_user_id,
                actor_role=actor_role,
                actor_email=actor_email,
                after_state={"pending_plan_code": target_plan.code, "pending_billing_cycle": cycle, "pending_seat_limit": new_seats},
                gateway_mode=mode,
                ip_address=ip_address,
                user_agent=user_agent,
            )
            await session.commit()
            return {
                "action": "downgrade_scheduled",
                "effective_at": sub.current_period_end.isoformat(),
                "pending_plan_code": target_plan.code,
                "pending_billing_cycle": cycle,
                "pending_seat_limit": new_seats,
            }

    await record_billing_audit(
        session,
        company_id=company_id,
        action="PLAN_CHANGE_CHECKOUT_QUOTED",
        resource_type="billing_subscription",
        resource_id=str(sub.id),
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        after_state={"target_plan_code": target_plan.code, "target_billing_cycle": cycle, "target_seats": new_seats, "total_amount_paise": quote.total_amount_paise},
        gateway_mode=mode,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await session.commit()

    # Upgrades (or immediate cycle change) require verified payment checkout
    return {
        "action": "checkout_required",
        "quote": serialize_quote(quote),
    }


async def cancel_subscription(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    immediate: bool = False,
    reason: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> BillingSubscription:
    mode = _active_mode()
    sub = (
        await session.execute(
            select(BillingSubscription)
            .where(
                BillingSubscription.company_id == company_id,
                BillingSubscription.gateway_mode == mode,
                BillingSubscription.status.notin_([BillingSubscriptionStatus.CANCELLED.value, BillingSubscriptionStatus.EXPIRED.value]),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if sub is None:
        raise AppException(message="No active subscription found to cancel.", status_code=404, code="SUBSCRIPTION_NOT_FOUND")

    if sub.billing_mode == "razorpay_recurring" and sub.razorpay_subscription_id:
        await razorpay_service.cancel_subscription_async(sub.razorpay_subscription_id, cancel_at_cycle_end=not immediate)

    now = datetime.now(timezone.utc)
    sub.cancellation_reason = (reason or "Requested by HR Admin").strip()[:500]
    if immediate or sub.status == BillingSubscriptionStatus.TRIALING.value:
        sub.cancel_at_period_end = False
        sub.cancelled_at = now
        await _transition_subscription(
            session,
            sub,
            to_status=BillingSubscriptionStatus.CANCELLED.value,
            event_type="subscription.cancelled_immediately",
            source="api",
            actor_user_id=actor_user_id,
            payload={"reason": sub.cancellation_reason},
        )
    else:
        sub.cancel_at_period_end = True
        sub.cancelled_at = now
        session.add(
            BillingSubscriptionEvent(
                subscription_id=sub.id,
                company_id=company_id,
                event_type="subscription.cancel_scheduled",
                from_status=sub.status,
                to_status=sub.status,
                actor_user_id=actor_user_id,
                source="api",
                payload_json={"effective_end": sub.current_period_end.isoformat() if sub.current_period_end else None, "reason": sub.cancellation_reason},
            )
        )

    await sync_company_entitlements(session, company_id, gateway_mode=mode)
    await record_billing_audit(
        session,
        company_id=company_id,
        action="SUBSCRIPTION_CANCELLED",
        resource_type="billing_subscription",
        resource_id=str(sub.id),
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        after_state={"immediate": immediate, "status": sub.status, "cancel_at_period_end": sub.cancel_at_period_end},
        gateway_mode=mode,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    plan = await session.get(BillingPlan, sub.plan_id)
    await send_billing_email(
        session,
        company_id=company_id,
        event_type="subscription_cancelled",
        dedupe_key=f"subscription_cancelled:{sub.id}:{now.strftime('%Y%m%d%H')}",
        context={
            "plan_name": plan.name if plan else "OFC360",
            "cancellation_mode": "Immediate" if immediate else "End of billing cycle",
            "effective_end_date": (now if immediate else (sub.current_period_end or now)).strftime("%Y-%m-%d"),
            "cancellation_reason": sub.cancellation_reason,
        },
        gateway_mode=mode,
    )
    await session.commit()
    return sub


async def resume_subscription(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    actor_user_id: Optional[uuid.UUID] = None,
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> BillingSubscription:
    mode = _active_mode()
    sub = (
        await session.execute(
            select(BillingSubscription)
            .where(
                BillingSubscription.company_id == company_id,
                BillingSubscription.gateway_mode == mode,
                BillingSubscription.status.notin_([BillingSubscriptionStatus.CANCELLED.value, BillingSubscriptionStatus.EXPIRED.value]),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if sub is None:
        raise AppException(message="No resumable subscription found.", status_code=404, code="SUBSCRIPTION_NOT_FOUND")

    if sub.status == BillingSubscriptionStatus.PAUSED.value:
        if sub.billing_mode == "razorpay_recurring" and sub.razorpay_subscription_id:
            await razorpay_service.resume_subscription_async(sub.razorpay_subscription_id)
        await _transition_subscription(
            session,
            sub,
            to_status=BillingSubscriptionStatus.ACTIVE.value,
            event_type="subscription.resumed",
            source="api",
            actor_user_id=actor_user_id,
        )
    elif sub.cancel_at_period_end:
        sub.cancel_at_period_end = False
        sub.cancelled_at = None
        session.add(
            BillingSubscriptionEvent(
                subscription_id=sub.id,
                company_id=company_id,
                event_type="subscription.cancellation_reverted",
                from_status=sub.status,
                to_status=sub.status,
                actor_user_id=actor_user_id,
                source="api",
            )
        )
    else:
        raise AppException(message="Subscription is already active and not pending cancellation.", status_code=409, code="SUBSCRIPTION_NOT_RESUMABLE")

    await sync_company_entitlements(session, company_id, gateway_mode=mode)
    await record_billing_audit(
        session,
        company_id=company_id,
        action="SUBSCRIPTION_RESUMED",
        resource_type="billing_subscription",
        resource_id=str(sub.id),
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        after_state={"status": sub.status, "cancel_at_period_end": sub.cancel_at_period_end},
        gateway_mode=mode,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await session.commit()
    return sub


async def _validate_refundable_balance(
    session: AsyncSession,
    *,
    payment: BillingPayment,
    amount_paise: Optional[int],
) -> int:
    """Validate payment capture status, requested amount, and non-conflicting pending refunds."""
    if payment.status not in {BillingPaymentStatus.CAPTURED.value, BillingPaymentStatus.PARTIALLY_REFUNDED.value}:
        raise AppException(message=f"Payment in status '{payment.status}' cannot be refunded.", status_code=409, code="PAYMENT_NOT_REFUNDABLE")
    if not payment.razorpay_payment_id:
        raise AppException(message="Payment has no Razorpay payment ID.", status_code=409, code="MISSING_PROVIDER_PAYMENT_ID")

    refundable_paise = int(payment.amount_paise) - int(payment.refunded_paise or 0)
    req_amount = refundable_paise if amount_paise is None else int(amount_paise)
    if req_amount <= 0 or req_amount > refundable_paise:
        raise AppException(
            message=f"Refund amount ({req_amount} paise) exceeds refundable balance ({refundable_paise} paise).",
            status_code=409,
            code="REFUND_EXCEEDS_BALANCE",
        )

    pending_sum = (
        await session.execute(
            select(func.coalesce(func.sum(BillingRefund.amount_paise), 0)).where(
                BillingRefund.payment_id == payment.id,
                BillingRefund.status.in_([RefundStatus.REQUESTED.value, RefundStatus.APPROVED.value, RefundStatus.PENDING.value]),
            )
        )
    ).scalar() or 0
    if int(pending_sum) + req_amount > refundable_paise:
        raise AppException(message="Pending refunds would exceed remaining refundable balance.", status_code=409, code="REFUND_PENDING_CONFLICT")
    return req_amount


async def list_organization_refunds(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    payment_id: Optional[uuid.UUID] = None,
    limit: int = 50,
    offset: int = 0,
) -> List[BillingRefund]:
    """List tenant-scoped billing refund requests and processed refunds."""
    stmt = (
        select(BillingRefund)
        .where(
            BillingRefund.company_id == company_id,
            BillingRefund.gateway_mode == _active_mode(),
        )
        .order_by(BillingRefund.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    if payment_id is not None:
        stmt = stmt.where(BillingRefund.payment_id == payment_id)
    return list((await session.execute(stmt)).scalars().all())


async def request_organization_refund(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    payment_id: uuid.UUID,
    amount_paise: Optional[int],
    reason: str,
    idempotency_key: Optional[str],
    actor_user_id: Optional[uuid.UUID],
    actor_role: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> BillingRefund:
    """Create a tenant refund request (REQUESTED) subject to backend refund policy for admin review."""
    clean_reason = (reason or "").strip()
    if len(clean_reason) < 3:
        raise AppException(message="A clear refund reason is required.", status_code=400, code="REFUND_REASON_REQUIRED")

    policy = await get_platform_policy(session)
    policy_meta = policy.metadata_json or {}
    if policy_meta.get("self_serve_refunds_enabled", True) is False:
        raise AppException(
            message="Self-serve refund requests are disabled by backend refund policy.",
            status_code=403,
            code="REFUND_POLICY_FORBIDDEN",
        )

    payment = (
        await session.execute(
            select(BillingPayment)
            .where(BillingPayment.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if payment is None:
        raise AppException(message="Payment not found.", status_code=404, code="PAYMENT_NOT_FOUND")
    if payment.company_id != company_id:
        raise AppException(message="This payment does not belong to your organization.", status_code=403, code="CROSS_TENANT_ACCESS_DENIED")
    if payment.gateway_mode != _active_mode():
        raise AppException(message="Refund mode mismatch.", status_code=409, code="GATEWAY_MODE_MISMATCH")

    now = datetime.now(timezone.utc)
    refund_window_days = int(policy_meta.get("refund_window_days", 30) or 0)
    captured_ts = payment.captured_at or payment.created_at
    if refund_window_days > 0 and captured_ts and (now - captured_ts) > timedelta(days=refund_window_days):
        raise AppException(
            message=f"Refund requests must be submitted within {refund_window_days} days of payment capture.",
            status_code=409,
            code="REFUND_WINDOW_EXPIRED",
        )

    idem = (idempotency_key or "").strip() or _request_digest(
        {"tenant_refund": True, "company": company_id, "payment": payment.id, "amount": amount_paise, "reason": clean_reason}
    )
    if len(idem) > 120:
        raise AppException(message="Invalid refund key.", status_code=400, code="INVALID_KEY")
    existing = await session.scalar(select(BillingRefund).where(BillingRefund.idempotency_key == idem))
    if existing:
        if (
            existing.company_id != company_id
            or existing.payment_id != payment.id
            or (amount_paise is not None and existing.amount_paise != amount_paise)
            or existing.reason != clean_reason
        ):
            raise AppException(message="Refund key conflict.", status_code=409, code="IDEMPOTENCY_KEY_CONFLICT")
        return existing

    req_amount = await _validate_refundable_balance(session, payment=payment, amount_paise=amount_paise)
    invoice = (await session.execute(select(BillingInvoice).where(BillingInvoice.payment_id == payment.id))).scalar_one_or_none()

    refund_row = BillingRefund(
        company_id=company_id,
        payment_id=payment.id,
        invoice_id=invoice.id if invoice else None,
        gateway_mode=payment.gateway_mode,
        razorpay_refund_id=None,
        idempotency_key=idem,
        amount_paise=req_amount,
        currency=payment.currency,
        speed="normal",
        reason=clean_reason,
        status=RefundStatus.REQUESTED.value,
        requested_by=actor_user_id,
        approved_by=None,
        approved_at=None,
        processed_at=None,
        apply_entitlement_action="none",
        provider_payload_json={"source": "organization_request", "refund_policy_notes": policy.refund_policy_notes},
    )
    session.add(refund_row)
    await session.flush()

    await record_billing_audit(
        session,
        company_id=company_id,
        action="REFUND_REQUESTED",
        resource_type="billing_refund",
        resource_id=str(refund_row.id),
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        actor_email=actor_email,
        after_state={
            "payment_id": str(payment.id),
            "amount_paise": req_amount,
            "reason": clean_reason,
            "status": refund_row.status,
        },
        gateway_mode=payment.gateway_mode,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await session.commit()
    return refund_row


async def initiate_super_admin_refund(
    session: AsyncSession,
    *,
    payment_id: uuid.UUID,
    amount_paise: Optional[int],
    reason: str,
    speed: str = "normal",
    entitlement_action: str = "none",
    idempotency_key: Optional[str],
    admin_user_id: Optional[uuid.UUID],
    admin_email: Optional[str],
) -> BillingRefund:
    """Super Admin-only refund initiation with refundable balance guard and idempotency."""
    clean_reason = (reason or "").strip()
    if entitlement_action not in {"none", "cancel_immediately"}:
        raise AppException(message="Schedule a specific plan change separately.", status_code=400, code="REFUND_ACTION_UNSUPPORTED")
    if len(clean_reason) < 3:
        raise AppException(message="A clear refund reason is required.", status_code=400, code="REFUND_REASON_REQUIRED")

    payment = (
        await session.execute(
            select(BillingPayment)
            .where(BillingPayment.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if payment is None:
        raise AppException(message="Payment not found.", status_code=404, code="PAYMENT_NOT_FOUND")
    if payment.gateway_mode != _active_mode():
        raise AppException(message="Refund mode mismatch.", status_code=409, code="GATEWAY_MODE_MISMATCH")
    idem = (idempotency_key or "").strip() or _request_digest({
        "payment": payment.id, "amount": amount_paise, "reason": clean_reason, "action": entitlement_action})
    if len(idem) > 120:
        raise AppException(message="Invalid refund key.", status_code=400, code="INVALID_KEY")
    existing = await session.scalar(select(BillingRefund).where(BillingRefund.idempotency_key == idem))
    if existing:
        if (existing.payment_id != payment.id or (amount_paise is not None and existing.amount_paise != amount_paise)
                or existing.reason != clean_reason or existing.apply_entitlement_action != entitlement_action
                or existing.speed != speed):
            raise AppException(message="Refund key conflict.", status_code=409, code="IDEMPOTENCY_KEY_CONFLICT")
        return existing
    req_amount = await _validate_refundable_balance(session, payment=payment, amount_paise=amount_paise)

    invoice = (
        await session.execute(select(BillingInvoice).where(BillingInvoice.payment_id == payment.id))
    ).scalar_one_or_none()

    receipt = razorpay_service.sanitize_receipt(f"rf_{uuid.uuid4().hex[:16]}")
    now = datetime.now(timezone.utc)

    refund_row = BillingRefund(
        company_id=payment.company_id,
        payment_id=payment.id,
        invoice_id=invoice.id if invoice else None,
        gateway_mode=payment.gateway_mode,
        razorpay_refund_id=None,
        idempotency_key=idem,
        amount_paise=req_amount,
        currency=payment.currency,
        speed=speed,
        reason=clean_reason,
        status=RefundStatus.PENDING.value,
        requested_by=admin_user_id,
        approved_by=admin_user_id,
        approved_at=now,
        processed_at=None,
        apply_entitlement_action=entitlement_action,
        provider_payload_json={"receipt": receipt},
    )
    session.add(refund_row)
    await session.flush()

    await record_billing_audit(session, company_id=payment.company_id, action="REFUND_REQUESTED",
        resource_type="billing_refund", resource_id=str(refund_row.id), actor_user_id=admin_user_id,
        after_state={"payment_id": str(payment.id), "amount_paise": req_amount})
    await session.commit()
    rzp_refund = await razorpay_service.refund_payment_async(
        payment.razorpay_payment_id, amount_paise=req_amount, speed=speed, receipt=receipt,
        notes={"payment_id": str(payment.id), "idempotency_key": idem})
    payment = await session.get(BillingPayment, payment_id, with_for_update=True, populate_existing=True)
    await session.refresh(refund_row, with_for_update=True)
    if refund_row.status == "PROCESSED":
        return refund_row
    if (not str(rzp_refund.get("id") or "").startswith("rfnd_")
            or rzp_refund.get("payment_id") != payment.razorpay_payment_id
            or rzp_refund.get("amount") != req_amount or rzp_refund.get("currency") != payment.currency):
        raise AppException(message="Refund requires reconciliation.", status_code=409, code="REFUND_MISMATCH")
    refund_row.razorpay_refund_id = rzp_refund["id"]
    rzp_status = rzp_refund.get("status")
    if rzp_status == "failed":
        refund_row.status = "FAILED"
    elif rzp_status == "processed":
        refund_row.status = "PROCESSED"
        refund_row.processed_at = datetime.now(timezone.utc)
        await apply_processed_refund_effects(session, payment=payment, refund=refund_row, invoice=invoice, admin_user_id=admin_user_id)
    else:
        await send_billing_email(
            session,
            company_id=payment.company_id,
            event_type="refund_initiated",
            dedupe_key=f"refund_initiated:{refund_row.id}",
            context={
                "amount_formatted": format_inr(req_amount),
                "payment_reference": payment.razorpay_payment_id,
                "refund_reason": clean_reason,
            },
            gateway_mode=payment.gateway_mode,
        )

    await record_billing_audit(
        session,
        company_id=payment.company_id,
        action="REFUND_INITIATED",
        resource_type="billing_refund",
        resource_id=str(refund_row.id),
        actor_user_id=admin_user_id,
        actor_role="super_admin",
        actor_email=admin_email,
        after_state={"amount_paise": req_amount, "status": refund_row.status, "razorpay_refund_id": refund_row.razorpay_refund_id},
        gateway_mode=payment.gateway_mode,
    )
    await session.commit()
    return refund_row


async def apply_processed_refund_effects(
    session: AsyncSession,
    *,
    payment: BillingPayment,
    refund: BillingRefund,
    invoice: Optional[BillingInvoice],
    admin_user_id: Optional[uuid.UUID] = None,
) -> None:
    """Apply confirmed provider refund to payment balance, invoice, credit note, and entitlements."""
    await session.flush()
    processed_total = (
        await session.execute(
            select(func.coalesce(func.sum(BillingRefund.amount_paise), 0)).where(
                BillingRefund.payment_id == payment.id,
                BillingRefund.status == RefundStatus.PROCESSED.value,
            )
        )
    ).scalar() or 0
    if processed_total > payment.amount_paise:
        raise AppException(message="Refund totals exceed capture.", status_code=409, code="REFUND_MISMATCH")
    payment.refunded_paise = int(processed_total)
    payment.status = (
        BillingPaymentStatus.REFUNDED.value
        if payment.refunded_paise >= payment.amount_paise
        else BillingPaymentStatus.PARTIALLY_REFUNDED.value
    )
    if invoice is not None:
        invoice.status = "refunded" if payment.status == BillingPaymentStatus.REFUNDED.value else "partially_refunded"
    cn = await create_credit_note_for_refund(session, refund=refund, invoice=invoice)

    if refund.apply_entitlement_action == "cancel_immediately" and payment.subscription_id:
        sub = await session.get(BillingSubscription, payment.subscription_id)
        if sub and sub.status not in {BillingSubscriptionStatus.CANCELLED.value, BillingSubscriptionStatus.EXPIRED.value}:
            await _transition_subscription(
                session,
                sub,
                to_status=BillingSubscriptionStatus.CANCELLED.value,
                event_type="subscription.cancelled_by_refund",
                source="super_admin",
                actor_user_id=admin_user_id,
                payload={"refund_id": str(refund.id)},
                force=True,
            )
            await sync_company_entitlements(session, payment.company_id, gateway_mode=payment.gateway_mode)

    await send_billing_email(
        session,
        company_id=payment.company_id,
        event_type="refund_completed",
        dedupe_key=f"refund_completed:{refund.id}",
        context={
            "amount_formatted": format_inr(refund.amount_paise),
            "refund_reference": refund.razorpay_refund_id or str(refund.id),
            "credit_note_number": cn.credit_note_number if cn else "-",
        },
        gateway_mode=payment.gateway_mode,
    )
