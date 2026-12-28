"""Centralized organization subscription entitlement & usage enforcement service."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import math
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
from app.services.billing_plans_catalog import (
    DEFAULT_TRIAL_ENTITLEMENTS,
    LIMIT_KEYS,
    STRICT_TRIAL_LIMITS,
    STRICT_TRIAL_MODULES,
    TRIAL_LOCKED_FEATURES,
    TRIAL_LOCKED_MESSAGES,
    TRIAL_MAX_EMPLOYEES,
)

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

_AI_CATEGORY_FIELDS: Dict[str, tuple[str, str, str]] = {
    "jd_generation": ("ai_jd_generations_count", "max_ai_jd_generations", "AI JD generation"),
    "ai_interview": ("ai_interviews_count", "max_ai_interviews", "AI interview"),
    "hr_assistant": ("ai_hr_messages_count", "max_ai_hr_messages", "AI HR Assistant message"),
    "general": ("ai_requests_count", "max_ai_requests_monthly", "AI request"),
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
        return "NONE"
    now = now or datetime.now(timezone.utc)
    st = sub.status

    if st == BillingSubscriptionStatus.TRIALING.value:
        trial_end = _utc(sub.trial_ends_at)
        if trial_end and trial_end <= now:
            return BillingSubscriptionStatus.EXPIRED.value
        return BillingSubscriptionStatus.TRIALING.value

    if st in {
        BillingSubscriptionStatus.ACTIVE.value,
        BillingSubscriptionStatus.PAST_DUE.value,
        BillingSubscriptionStatus.GRACE_PERIOD.value,
    }:
        period_end = _utc(sub.current_period_end)
        grace_end = _utc(sub.grace_period_ends_at)
        if period_end and period_end <= now:
            if sub.cancel_at_period_end:
                return BillingSubscriptionStatus.CANCELLED.value
            if grace_end and grace_end > now:
                return BillingSubscriptionStatus.GRACE_PERIOD.value
            if grace_days > 0 and grace_end is None and period_end + timedelta(days=grace_days) > now:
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


async def _compute_storage_bytes(session: AsyncSession, company_id: uuid.UUID) -> int:
    total_bytes = 0
    try:
        from app.models.document.company import CompanyDocument
        from app.models.employee_document import EmployeeDocument

        emp_bytes = (
            await session.execute(
                select(func.coalesce(func.sum(EmployeeDocument.file_size), 0))
                .join(Employee, Employee.id == EmployeeDocument.employee_id)
                .where(
                    Employee.company_id == company_id,
                    (EmployeeDocument.is_deleted.is_(False) | EmployeeDocument.is_deleted.is_(None)),
                )
            )
        ).scalar() or 0
        comp_bytes = (
            await session.execute(
                select(func.coalesce(func.sum(CompanyDocument.file_size), 0)).where(
                    CompanyDocument.company_id == company_id,
                    (CompanyDocument.is_deleted.is_(False) | CompanyDocument.is_deleted.is_(None)),
                )
            )
        ).scalar() or 0
        total_bytes = int(emp_bytes) + int(comp_bytes)
    except Exception:
        total_bytes = 0
    return total_bytes


async def sync_company_usage(session: AsyncSession, company_id: uuid.UUID) -> BillingUsage:
    """Count live active employees, jobs, and document storage for an organization."""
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

    storage_bytes = await _compute_storage_bytes(session, company_id)
    storage_mb = math.ceil(storage_bytes / (1024 * 1024)) if storage_bytes > 0 else 0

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
            ai_jd_generations_count=0,
            ai_interviews_count=0,
            ai_hr_messages_count=0,
            api_requests_count=0,
            storage_used_mb=storage_mb,
            last_synced_at=now,
        )
        session.add(usage)
    else:
        usage.active_employees_count = active_seats
        usage.active_jobs_count = active_jobs
        if storage_bytes > 0 or not usage.storage_used_mb:
            usage.storage_used_mb = storage_mb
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
    if not gateway_mode:
        from app.services.billing_service import _active_mode
        gateway_mode = _active_mode()
    if gateway_mode:
        sub_stmt = sub_stmt.where(BillingSubscription.gateway_mode == gateway_mode)
    sub = (await session.execute(sub_stmt)).scalars().first()

    effective_status = evaluate_effective_subscription_status(sub, grace_days=int(policy.grace_period_days or 0))
    plan: Optional[BillingPlan] = None
    if sub is not None:
        plan = await session.get(BillingPlan, sub.plan_id)

    read_only = effective_status not in _ACTIVE_ENTITLED_STATUSES
    is_trial = effective_status == BillingSubscriptionStatus.TRIALING.value

    if sub is None:
        plan_code = "none"
        max_employees = 0 if not policy.free_plan_enabled else TRIAL_MAX_EMPLOYEES
        modules = {"core_hr": bool(policy.free_plan_enabled), "billing": True, "data_export": True}
        effective_until = None
        read_only = not policy.free_plan_enabled
        limits: Dict[str, Any] = {"is_trial": False}
        max_jobs = None
        max_ai = None
        max_storage = None
    elif is_trial:
        # Strictly enforce 14-day Free Trial caps and locks regardless of referenced plan code.
        plan_code = plan.code if plan else "free_trial"
        raw_seats = int(sub.seat_limit or 0)
        max_employees = min(raw_seats, TRIAL_MAX_EMPLOYEES)
        modules = {**STRICT_TRIAL_MODULES, "billing": True, "data_export": True}
        limits = {**STRICT_TRIAL_LIMITS, "max_employees": max_employees, "is_trial": True}
        max_jobs = limits["max_active_jobs"]
        max_ai = limits["max_ai_requests_monthly"]
        max_storage = limits["max_storage_mb"]
        effective_until = sub.trial_ends_at
    else:
        plan_ent = dict(plan.entitlements_json or {}) if plan else {}
        plan_code = plan.code if plan else "starter_hr"
        max_employees = int(sub.seat_limit or 0)
        modules = {k: bool(v) for k, v in plan_ent.items() if isinstance(v, bool)}
        if read_only:
            modules = {k: False for k in modules}
        modules["billing"] = True
        modules["data_export"] = True
        limits = {k: plan_ent.get(k) for k in LIMIT_KEYS if k in plan_ent}
        limits["is_trial"] = False
        max_jobs = plan_ent.get("max_active_jobs")
        max_ai = plan_ent.get("max_ai_requests_monthly")
        max_storage = plan_ent.get("max_storage_mb")
        effective_until = sub.grace_period_ends_at or sub.current_period_end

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
            limits_json=limits,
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
        ent.limits_json = limits
        ent.read_only_mode = read_only
        ent.effective_until = effective_until
        ent.source = "subscription" if sub else "policy"
    await session.flush()
    return ent


def _ent_limits(ent: BillingEntitlement) -> Dict[str, Any]:
    return dict(getattr(ent, "limits_json", None) or {})


async def get_entitlement_snapshot(session: AsyncSession, company_id: uuid.UUID) -> Dict[str, Any]:
    ent = await sync_company_entitlements(session, company_id)
    usage = await sync_company_usage(session, company_id)
    limits = _ent_limits(ent)
    is_trial = bool(limits.get("is_trial", False))
    locked_features = sorted(
        f for f in TRIAL_LOCKED_FEATURES if not (ent.enabled_modules or {}).get(f, False)
    )
    return {
        "company_id": str(company_id),
        "plan_code": ent.plan_code,
        "is_trial": is_trial,
        "max_employees": ent.max_employees,
        "used_employees": usage.active_employees_count,
        "available_seats": max(0, ent.max_employees - usage.active_employees_count),
        "enabled_modules": ent.enabled_modules,
        "locked_features": locked_features,
        "limits": limits,
        "max_hr_admins": limits.get("max_hr_admins"),
        "max_locations": limits.get("max_locations"),
        "max_custom_roles": limits.get("max_custom_roles"),
        "max_leave_policies": limits.get("max_leave_policies"),
        "max_shifts": limits.get("max_shifts"),
        "max_active_jobs": ent.max_active_jobs,
        "active_jobs_count": usage.active_jobs_count,
        "max_ai_requests_monthly": ent.max_ai_requests_monthly,
        "ai_requests_count": usage.ai_requests_count,
        "max_ai_jd_generations": limits.get("max_ai_jd_generations"),
        "ai_jd_generations_count": int(getattr(usage, "ai_jd_generations_count", 0) or 0),
        "max_ai_interviews": limits.get("max_ai_interviews"),
        "ai_interviews_count": int(getattr(usage, "ai_interviews_count", 0) or 0),
        "max_ai_hr_messages": limits.get("max_ai_hr_messages"),
        "ai_hr_messages_count": int(getattr(usage, "ai_hr_messages_count", 0) or 0),
        "max_api_requests_monthly": limits.get("max_api_requests_monthly"),
        "api_requests_count": int(getattr(usage, "api_requests_count", 0) or 0),
        "max_storage_mb": ent.max_storage_mb,
        "storage_used_mb": usage.storage_used_mb,
        "read_only_mode": ent.read_only_mode,
        "effective_until": ent.effective_until.isoformat() if ent.effective_until else None,
    }


def _enforcement_enabled() -> bool:
    return bool(settings.BILLING_ENABLED and settings.BILLING_ENFORCE_ENTITLEMENTS)


def _assert_not_read_only(ent: BillingEntitlement) -> None:
    if ent.read_only_mode:
        raise AppException(
            message="Subscription has expired. Only billing recovery, read-only views, and data exports remain accessible.",
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            code="SUBSCRIPTION_EXPIRED_READ_ONLY",
        )


async def assert_can_add_employees(
    session: AsyncSession,
    company_id: uuid.UUID,
    *,
    additional_count: int = 1,
) -> None:
    """Enforce subscription status and seat limits before adding/inviting employees."""
    if not _enforcement_enabled():
        return

    from app.models.company import Company
    await session.execute(select(Company.id).where(Company.id == company_id).with_for_update())
    ent = await sync_company_entitlements(session, company_id)
    if ent.read_only_mode:
        raise AppException(
            message="Organization subscription is inactive or expired. Please renew your plan in Billing to add employees.",
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            code="SUBSCRIPTION_INACTIVE",
        )

    usage = await sync_company_usage(session, company_id)
    if (usage.active_employees_count + additional_count) > ent.max_employees:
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
    """Enforce module entitlement, trial locks, and usage caps on backend endpoints."""
    if not _enforcement_enabled():
        return

    ent = await sync_company_entitlements(session, company_id)
    if feature_key in {"billing", "data_export"}:
        return
    _assert_not_read_only(ent)

    modules = ent.enabled_modules or {}
    limits = _ent_limits(ent)
    is_trial = bool(limits.get("is_trial", False))

    if feature_key in TRIAL_LOCKED_FEATURES:
        if is_trial and not modules.get(feature_key, False):
            raise AppException(
                message=TRIAL_LOCKED_MESSAGES[feature_key],
                status_code=status.HTTP_403_FORBIDDEN,
                code="TRIAL_FEATURE_LOCKED",
            )
        # Preserve backward compatibility for non-trial legacy/test plans that enable payroll
        # without explicitly listing bank_advice_export / payment_batch_disbursement.
        if (
            feature_key in {"bank_advice_export", "payment_batch_disbursement"}
            and feature_key not in modules
            and modules.get("payroll", False)
            and not is_trial
        ):
            return

    if not modules.get(feature_key, False):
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


async def assert_ai_quota(
    session: AsyncSession,
    company_id: uuid.UUID,
    *,
    category: str = "general",
    additional_count: int = 1,
) -> None:
    """Enforce plan module access, per-feature trial AI caps, and monthly AI quota."""
    if not _enforcement_enabled():
        return

    ent = await sync_company_entitlements(session, company_id)
    _assert_not_read_only(ent)
    modules = ent.enabled_modules or {}
    limits = _ent_limits(ent)

    if category == "ai_interview":
        if not modules.get("ai_interview", False):
            raise AppException(
                message=f"Module 'ai_interview' is not enabled on your current plan ({ent.plan_code}). Upgrade in Billing.",
                status_code=status.HTTP_403_FORBIDDEN,
                code="FEATURE_NOT_ENTITLED",
            )
    elif category == "jd_generation":
        if not (modules.get("ai_copilot", False) or modules.get("recruitment", False)):
            raise AppException(
                message=f"AI JD generation is not enabled on your current plan ({ent.plan_code}). Upgrade in Billing.",
                status_code=status.HTTP_403_FORBIDDEN,
                code="FEATURE_NOT_ENTITLED",
            )
    else:
        if not modules.get("ai_copilot", False):
            raise AppException(
                message=f"Module 'ai_copilot' is not enabled on your current plan ({ent.plan_code}). Upgrade in Billing.",
                status_code=status.HTTP_403_FORBIDDEN,
                code="FEATURE_NOT_ENTITLED",
            )

    usage = await sync_company_usage(session, company_id)

    # Check category-specific cap (strictly enforced during Free Trial and when explicitly configured).
    if category in _AI_CATEGORY_FIELDS and category != "general":
        count_attr, limit_key, label = _AI_CATEGORY_FIELDS[category]
        cap = limits.get(limit_key)
        if cap is not None:
            current = int(getattr(usage, count_attr, 0) or 0)
            if (current + additional_count) > int(cap):
                raise AppException(
                    message=f"{label} quota reached ({current}/{int(cap)}) on your current plan ({ent.plan_code}). Upgrade in Billing.",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="AI_QUOTA_EXCEEDED",
                )

    if ent.max_ai_requests_monthly is not None:
        if (int(usage.ai_requests_count or 0) + additional_count) > int(ent.max_ai_requests_monthly):
            raise AppException(
                message=f"Monthly AI usage quota reached ({int(usage.ai_requests_count or 0)}/{int(ent.max_ai_requests_monthly)}). Upgrade in Billing.",
                status_code=status.HTTP_403_FORBIDDEN,
                code="AI_QUOTA_EXCEEDED",
            )


async def increment_ai_usage(
    session: AsyncSession,
    company_id: uuid.UUID,
    delta: int = 1,
    *,
    category: str = "general",
) -> None:
    usage = await sync_company_usage(session, company_id)
    usage.ai_requests_count = max(0, int(usage.ai_requests_count or 0) + delta)
    if category in _AI_CATEGORY_FIELDS and category != "general":
        count_attr = _AI_CATEGORY_FIELDS[category][0]
        current = int(getattr(usage, count_attr, 0) or 0)
        setattr(usage, count_attr, max(0, current + delta))
    await session.flush()


async def assert_storage_available(
    session: AsyncSession,
    company_id: uuid.UUID,
    additional_bytes: int,
) -> None:
    """Enforce organization storage quota before accepting uploaded files."""
    if not _enforcement_enabled():
        return

    ent = await sync_company_entitlements(session, company_id)
    _assert_not_read_only(ent)
    if ent.max_storage_mb is None:
        return

    usage = await sync_company_usage(session, company_id)
    current_bytes = await _compute_storage_bytes(session, company_id)
    max_bytes = int(ent.max_storage_mb) * 1024 * 1024
    effective_used = max(current_bytes, int(usage.storage_used_mb or 0) * 1024 * 1024)
    if (effective_used + max(0, int(additional_bytes))) > max_bytes:
        raise AppException(
            message=(
                f"Storage limit exceeded ({math.ceil(effective_used / (1024 * 1024))}/{int(ent.max_storage_mb)} MB). "
                "Upgrade your plan in Billing to upload more files."
            ),
            status_code=status.HTTP_403_FORBIDDEN,
            code="STORAGE_LIMIT_EXCEEDED",
        )


async def increment_storage_usage(
    session: AsyncSession,
    company_id: uuid.UUID,
    added_bytes: int,
) -> None:
    if added_bytes <= 0:
        return
    usage = await sync_company_usage(session, company_id)
    current_bytes = await _compute_storage_bytes(session, company_id)
    if current_bytes > 0:
        usage.storage_used_mb = math.ceil(current_bytes / (1024 * 1024))
    else:
        usage.storage_used_mb = int(usage.storage_used_mb or 0) + math.ceil(added_bytes / (1024 * 1024))
    await session.flush()


async def assert_resource_limit(
    session: AsyncSession,
    company_id: uuid.UUID,
    limit_key: str,
    current_count: int,
    additional_count: int = 1,
    *,
    resource_label: Optional[str] = None,
    error_code: Optional[str] = None,
) -> None:
    """Enforce integer plan limits (HR/Admins, locations, custom roles, leave policies, shifts, jobs)."""
    if not _enforcement_enabled():
        return

    ent = await sync_company_entitlements(session, company_id)
    _assert_not_read_only(ent)
    limits = _ent_limits(ent)
    cap = ent.max_active_jobs if limit_key == "max_active_jobs" else limits.get(limit_key)
    if cap is None:
        return
    if (int(current_count) + int(additional_count)) > int(cap):
        label = resource_label or limit_key.removeprefix("max_").replace("_", " ")
        code = error_code or ("JOB_LIMIT_EXCEEDED" if limit_key == "max_active_jobs" else "RESOURCE_LIMIT_EXCEEDED")
        raise AppException(
            message=f"{label.capitalize()} limit reached ({int(current_count)}/{int(cap)}) on your current plan ({ent.plan_code}). Upgrade in Billing.",
            status_code=status.HTTP_403_FORBIDDEN,
            code=code,
        )


async def assert_api_quota(session: AsyncSession, company_id: uuid.UUID, *, additional_count: int = 1) -> None:
    """Enforce monthly API request quota when configured for the active plan."""
    if not _enforcement_enabled():
        return

    ent = await sync_company_entitlements(session, company_id)
    _assert_not_read_only(ent)
    cap = _ent_limits(ent).get("max_api_requests_monthly")
    if cap is None:
        return
    usage = await sync_company_usage(session, company_id)
    current = int(getattr(usage, "api_requests_count", 0) or 0)
    if (current + additional_count) > int(cap):
        raise AppException(
            message=f"Monthly API request quota reached ({current}/{int(cap)}). Upgrade your plan in Billing.",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code="API_QUOTA_EXCEEDED",
        )


async def increment_api_usage(session: AsyncSession, company_id: uuid.UUID, delta: int = 1) -> None:
    usage = await sync_company_usage(session, company_id)
    current = int(getattr(usage, "api_requests_count", 0) or 0)
    usage.api_requests_count = max(0, current + delta)
    await session.flush()
