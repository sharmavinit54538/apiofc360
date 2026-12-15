"""Centralized organization subscription entitlement & usage enforcement service."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Dict, Optional
import uuid

from fastapi import status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppException
from app.models.billing import (
    BillingEntitlement,
    BillingPlan,
    BillingPlatformPolicy,
    BillingSubscription,
    BillingSubscriptionStatus,
    BillingUsage,
)
from app.models.employee import Employee
from app.models.recruitment import Job
from app.models.user import User

logger = logging.getLogger(__name__)

_ACTIVE_ENTITLED_STATUSES = {
    BillingSubscriptionStatus.FREE.value,
    BillingSubscriptionStatus.TRIALING.value,
    BillingSubscriptionStatus.ACTIVE.value,
    BillingSubscriptionStatus.GRACE_PERIOD.value,
    BillingSubscriptionStatus.PAST_DUE.value,
}

_TERMINAL_OR_BLOCKED_STATUSES = {
    BillingSubscriptionStatus.EXPIRED.value,
    BillingSubscriptionStatus.CANCELLED.value,
    BillingSubscriptionStatus.HALTED.value,
    BillingSubscriptionStatus.PAUSED.value,
}

DEFAULT_TRIAL_ENTITLEMENTS: Dict[str, Any] = {
    "core_hr": True,
    "attendance": True,
    "leave": True,
    "payroll": True,
    "recruitment": True,
    "ai_copilot": True,
    "ai_interview": True,
    "advanced_analytics": False,
    "multi_org": False,
    "max_active_jobs": 10,
    "max_ai_requests_monthly": 500,
    "max_storage_mb": 5120,
}


def _current_period_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def evaluate_effective_subscription_status(
    sub: Optional[BillingSubscription],
    *,
    now: Optional[datetime] = None,
    grace_days: int = 7,
) -> str:
    """Compute effective lifecycle status considering trial expiry, period end, and grace period."""
    if sub is None:
        return BillingSubscriptionStatus.FREE.value if False else "NONE"
    now = now or datetime.now(timezone.utc)
    st = sub.status

    if st == BillingSubscriptionStatus.TRIALING.value:
        trial_end = _utc(sub.trial_ends_at)
        if trial_end and trial_end <= now:
            return BillingSubscriptionStatus.EXPIRED.value
        return BillingSubscriptionStatus.TRIALING.value

    if st in {BillingSubscriptionStatus.ACTIVE.value, BillingSubscriptionStatus.PAST_DUE.value, BillingSubscriptionStatus.GRACE_PERIOD.value}:
        period_end = _utc(sub.current_period_end)
        grace_end = _utc(sub.grace_period_ends_at)
        if period_end and period_end <= now:
            if sub.cancel_at_period_end:
                return BillingSubscriptionStatus.CANCELLED.value
            if grace_end and grace_end > now:
                return BillingSubscriptionStatus.GRACE_PERIOD.value
            if grace_days > 0 and grace_end is None:
                return BillingSubscriptionStatus.GRACE_PERIOD.value
            return BillingSubscriptionStatus.EXPIRED.value
        return st

    return st


async def get_platform_policy(session: AsyncSession) -> BillingPlatformPolicy:
    policy = (
        await session.execute(select(BillingPlatformPolicy).where(BillingPlatformPolicy.policy_key == "default"))
    ).scalar_one_or_none()
    if policy is None:
        policy = BillingPlatformPolicy(
            policy_key="default",
            trial_days=settings.BILLING_DEFAULT_TRIAL_DAYS,
            grace_period_days=settings.BILLING_GRACE_PERIOD_DAYS,
            checkout_session_ttl_minutes=settings.BILLING_CHECKOUT_SESSION_TTL_MINUTES,
            recurring_subscriptions_enabled=settings.BILLING_RAZORPAY_SUBSCRIPTIONS_ENABLED,
            default_sac_code=settings.BILLING_SAC_CODE,
            supplier_legal_name=settings.BILLING_SUPPLIER_LEGAL_NAME,
            supplier_gstin=settings.BILLING_SUPPLIER_GSTIN or None,
            supplier_state_code=settings.BILLING_SUPPLIER_STATE_CODE or None,
            supplier_state_name=settings.BILLING_SUPPLIER_STATE_NAME or None,
            supplier_address=settings.BILLING_SUPPLIER_ADDRESS or None,
            supplier_email=settings.BILLING_SUPPLIER_EMAIL or None,
        )
        session.add(policy)
        await session.flush()
    return policy


async def sync_company_usage(session: AsyncSession, company_id: uuid.UUID) -> BillingUsage:
    """Count live active employees and jobs for an organization and update billing_usage."""
    emp_count = (
        await session.execute(
            select(func.count(Employee.id)).where(
                Employee.company_id == company_id,
                (Employee.is_deleted.is_(False) | Employee.is_deleted.is_(None)),
                (Employee.is_active.is_(True) | Employee.is_active.is_(None)),
            )
        )
    ).scalar()
    if emp_count is None:
        emp_count = 0

    # Also include active non-deleted users if company has users without employee rows yet
    user_count = (
        await session.execute(
            select(func.count(User.id)).where(
                User.company_id == company_id,
                (User.is_deleted.is_(False) | User.is_deleted.is_(None)),
                User.is_active.is_(True),
            )
        )
    ).scalar() or 0
    active_seats = max(int(emp_count), int(user_count))

    try:
        active_jobs = int(
            (
                await session.execute(
                    select(func.count(Job.id)).where(
                        Job.company_id == company_id,
                        func.lower(func.coalesce(Job.status, "open")).in_(["open", "active", "published"]),
                    )
                )
            ).scalar()
            or 0
        )
    except Exception:
        active_jobs = 0

    period_key = _current_period_key()
    usage = (
        await session.execute(
            select(BillingUsage).where(
                BillingUsage.company_id == company_id,
                BillingUsage.period_key == period_key,
            )
        )
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if usage is None:
        usage = BillingUsage(
            company_id=company_id,
            period_key=period_key,
            active_employees_count=active_seats,
            active_jobs_count=active_jobs,
            ai_requests_count=0,
            storage_used_mb=0,
            last_synced_at=now,
        )
        session.add(usage)
    else:
        usage.active_employees_count = active_seats
        usage.active_jobs_count = active_jobs
        usage.last_synced_at = now
    await session.flush()
    return usage


async def sync_company_entitlements(
    session: AsyncSession,
    company_id: uuid.UUID,
    *,
    gateway_mode: Optional[str] = None,
) -> BillingEntitlement:
    """Recompute and persist BillingEntitlement from the organization's authoritative subscription."""
    policy = await get_platform_policy(session)
    sub_stmt = (
        select(BillingSubscription)
        .where(BillingSubscription.company_id == company_id)
        .order_by(BillingSubscription.updated_at.desc())
    )
    if gateway_mode:
        sub_stmt = sub_stmt.where(BillingSubscription.gateway_mode == gateway_mode)
    sub = (await session.execute(sub_stmt)).scalars().first()

    effective_status = evaluate_effective_subscription_status(sub, grace_days=int(policy.grace_period_days or 0))
    plan: Optional[BillingPlan] = None
    if sub is not None:
        plan = await session.get(BillingPlan, sub.plan_id)

    read_only = effective_status in _TERMINAL_OR_BLOCKED_STATUSES
    if sub is None:
        plan_code = "none"
        max_employees = 0 if not policy.free_plan_enabled else 10
        modules = dict(DEFAULT_TRIAL_ENTITLEMENTS) if policy.free_plan_enabled else {k: False for k in DEFAULT_TRIAL_ENTITLEMENTS if isinstance(v := DEFAULT_TRIAL_ENTITLEMENTS[k], bool)}
        effective_until = None
        read_only = not policy.free_plan_enabled
        max_jobs = None
        max_ai = None
        max_storage = None
    else:
        plan_ent = dict(plan.entitlements_json or DEFAULT_TRIAL_ENTITLEMENTS) if plan else dict(DEFAULT_TRIAL_ENTITLEMENTS)
        plan_code = plan.code if plan else "starter_hr"
        max_employees = int(sub.seat_limit or (plan.included_employees if plan else 50))
        modules = {k: bool(v) for k, v in plan_ent.items() if isinstance(v, bool)}
        if read_only:
            modules = {k: False for k in modules}
            modules["billing"] = True
            modules["data_export"] = True
        else:
            modules["billing"] = True
            modules["data_export"] = True
        max_jobs = plan_ent.get("max_active_jobs")
        max_ai = plan_ent.get("max_ai_requests_monthly")
        max_storage = plan_ent.get("max_storage_mb")
        effective_until = sub.trial_ends_at if effective_status == BillingSubscriptionStatus.TRIALING.value else (sub.grace_period_ends_at or sub.current_period_end)

    ent = (
        await session.execute(select(BillingEntitlement).where(BillingEntitlement.company_id == company_id))
    ).scalar_one_or_none()
    if ent is None:
        ent = BillingEntitlement(
            company_id=company_id,
            subscription_id=sub.id if sub else None,
            plan_code=plan_code,
            max_employees=max_employees,
            enabled_modules=modules,
            max_active_jobs=max_jobs,
            max_ai_requests_monthly=max_ai,
            max_storage_mb=max_storage,
            read_only_mode=read_only,
            effective_until=effective_until,
            source="subscription" if sub else "policy",
        )
        session.add(ent)
    else:
        ent.subscription_id = sub.id if sub else None
        ent.plan_code = plan_code
        ent.max_employees = max_employees
        ent.enabled_modules = modules
        ent.max_active_jobs = max_jobs
        ent.max_ai_requests_monthly = max_ai
        ent.max_storage_mb = max_storage
        ent.read_only_mode = read_only
        ent.effective_until = effective_until
        ent.source = "subscription" if sub else "policy"
    await session.flush()
    return ent


async def get_entitlement_snapshot(session: AsyncSession, company_id: uuid.UUID) -> Dict[str, Any]:
    ent = await sync_company_entitlements(session, company_id)
    usage = await sync_company_usage(session, company_id)
    return {
        "company_id": str(company_id),
        "plan_code": ent.plan_code,
        "max_employees": ent.max_employees,
        "used_employees": usage.active_employees_count,
        "available_seats": max(0, ent.max_employees - usage.active_employees_count),
        "enabled_modules": ent.enabled_modules,
        "max_active_jobs": ent.max_active_jobs,
        "active_jobs_count": usage.active_jobs_count,
        "max_ai_requests_monthly": ent.max_ai_requests_monthly,
        "ai_requests_count": usage.ai_requests_count,
        "max_storage_mb": ent.max_storage_mb,
        "storage_used_mb": usage.storage_used_mb,
        "read_only_mode": ent.read_only_mode,
        "effective_until": ent.effective_until.isoformat() if ent.effective_until else None,
    }


async def assert_can_add_employees(
    session: AsyncSession,
    company_id: uuid.UUID,
    *,
    additional_count: int = 1,
) -> None:
    """Enforce subscription status and seat limits before adding/inviting employees."""
    if not settings.BILLING_ENABLED or not settings.BILLING_ENFORCE_ENTITLEMENTS:
        return

    # Only enforce on organizations that have an explicit billing subscription or entitlement record
    # (preserves backward compatibility for bare legacy/test fixture companies without billing records).
    sub = (
        await session.execute(
            select(BillingSubscription).where(BillingSubscription.company_id == company_id)
        )
    ).scalars().first()
    ent = (
        await session.execute(
            select(BillingEntitlement).where(BillingEntitlement.company_id == company_id)
        )
    ).scalar_one_or_none()
    if sub is None and ent is None:
        return

    ent = await sync_company_entitlements(session, company_id)
    if ent.read_only_mode:
        raise AppException(
            message="Organization subscription is inactive or expired. Please renew your plan in Billing to add employees.",
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            code="SUBSCRIPTION_INACTIVE",
        )

    usage = await sync_company_usage(session, company_id)
    if ent.max_employees > 0 and (usage.active_employees_count + additional_count) > ent.max_employees:
        raise AppException(
            message=(
                f"Employee seat limit reached ({usage.active_employees_count}/{ent.max_employees}). "
                "Upgrade your subscription seats in Billing to add more employees."
            ),
            status_code=status.HTTP_403_FORBIDDEN,
            code="EMPLOYEE_SEAT_LIMIT_EXCEEDED",
        )


async def assert_feature_enabled(
    session: AsyncSession,
    company_id: uuid.UUID,
    feature_key: str,
) -> None:
    """Enforce module entitlement and usage caps on backend endpoints."""
    if not settings.BILLING_ENABLED or not settings.BILLING_ENFORCE_ENTITLEMENTS:
        return

    sub = (
        await session.execute(
            select(BillingSubscription).where(BillingSubscription.company_id == company_id)
        )
    ).scalars().first()
    ent = (
        await session.execute(
            select(BillingEntitlement).where(BillingEntitlement.company_id == company_id)
        )
    ).scalar_one_or_none()
    if sub is None and ent is None:
        return

    ent = await sync_company_entitlements(session, company_id)
    if feature_key in {"billing", "data_export"}:
        return
    if ent.read_only_mode:
        raise AppException(
            message="Subscription has expired. Only billing recovery, read-only views, and data exports remain accessible.",
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            code="SUBSCRIPTION_EXPIRED_READ_ONLY",
        )
    if not (ent.enabled_modules or {}).get(feature_key, False):
        raise AppException(
            message=f"Module '{feature_key}' is not enabled on your current plan ({ent.plan_code}). Upgrade in Billing.",
            status_code=status.HTTP_403_FORBIDDEN,
            code="FEATURE_NOT_ENTITLED",
        )
    if feature_key == "recruitment" and ent.max_active_jobs is not None:
        usage = await sync_company_usage(session, company_id)
        if usage.active_jobs_count >= ent.max_active_jobs:
            raise AppException(
                message=f"Active job limit reached ({usage.active_jobs_count}/{ent.max_active_jobs}). Upgrade your plan.",
                status_code=status.HTTP_403_FORBIDDEN,
                code="JOB_LIMIT_EXCEEDED",
            )
    if feature_key in {"ai_copilot", "ai_interview"} and ent.max_ai_requests_monthly is not None:
        usage = await sync_company_usage(session, company_id)
        if usage.ai_requests_count >= ent.max_ai_requests_monthly:
            raise AppException(
                message=f"Monthly AI usage quota reached ({usage.ai_requests_count}/{ent.max_ai_requests_monthly}).",
                status_code=status.HTTP_403_FORBIDDEN,
                code="AI_QUOTA_EXCEEDED",
            )


async def increment_ai_usage(session: AsyncSession, company_id: uuid.UUID, delta: int = 1) -> None:
    usage = await sync_company_usage(session, company_id)
    usage.ai_requests_count = max(0, int(usage.ai_requests_count or 0) + delta)
    await session.flush()
