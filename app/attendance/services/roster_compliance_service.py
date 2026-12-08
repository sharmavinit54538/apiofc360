"""Enterprise Roster Governance: Audit, Transactional Outbox, Weekly Offs, Compliance, Swaps, Rotations & Templates."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import String, and_, cast, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.services.roster_rbac import (
    assert_manager_team_scope,
    canonical_roster_role,
    is_org_wide_roster_operator,
)
from app.attendance.services.validation_service import assert_attendance_period_editable
from app.attendance.utils.timezone import (
    company_today,
    elapsed_seconds,
    get_company_tz,
    get_employee_tz,
    shift_end_datetime,
    shift_start_datetime,
    to_utc,
)
from app.core.exceptions import AppException
from app.middleware.request_id import get_current_correlation_id, get_current_request_id
from app.models.calendar.holiday import HolidayCalendar
from app.models.company import Branch, Company
from app.models.department import Department
from app.models.employee import Employee
from app.models.exit import EmployeeExit
from app.models.leave import LeaveRequest
from app.models.onboarding import CompanySettings
from app.models.roster_domain import (
    DEFAULT_SHIFT_PRECEDENCE,
    EmployeeWeeklyOffSchedule,
    RosterAuditLog,
    RosterNotificationOutbox,
    RosterPolicy,
    RosterStaffingRule,
    RosterTemplate,
    RosterTemplateVersion,
    ShiftRotationAssignment,
    ShiftRotationPattern,
    ShiftSwapRequest,
)
from app.models.shift import Shift, ShiftVersion
from app.models.shift_plan import (
    EntryApprovalStatus,
    ShiftPlan,
    ShiftPlanEntry,
    ShiftPlanRevision,
    ShiftPlanSource,
    ShiftPlanStatus,
    ShiftType,
)
from app.models.user import User, UserRole
from app.services.calendar_service import _is_holiday_applicable_to_employee, project_holiday_date
from app.services.notification_service import notify

logger = logging.getLogger(__name__)

_INELIGIBLE_EMPLOYMENT_STATUSES = frozenset(
    {"INACTIVE", "SUSPENDED", "TERMINATED", "RESIGNED", "SEPARATED", "EXITED", "ABSCONDED"}
)
_EXITED_BLOCKING_EXIT_STATUSES = frozenset(
    {"SUBMITTED", "MANAGER_APPROVED", "HR_APPROVED", "APPROVED", "COMPLETED", "IN_CLEARANCE", "CLEARED"}
)
_OFF_SHIFT_TYPES = frozenset({ShiftType.OFF, ShiftType.WEEKLY_OFF, ShiftType.HOLIDAY, ShiftType.LEAVE})


def json_safe(value: Any) -> Any:
    """Serialize UUID, date, datetime, time, Decimal, and nested structures cleanly for JSONB."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [json_safe(v) for v in value]
    if hasattr(value, "value"):
        return value.value
    return str(value)


def record_roster_audit(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    actor_id: Optional[uuid.UUID],
    entity_type: str,
    entity_id: Optional[str],
    action: str,
    employee_id: Optional[uuid.UUID] = None,
    previous_values: Optional[Dict[str, Any]] = None,
    new_values: Optional[Dict[str, Any]] = None,
    reason: Optional[str] = None,
    exception_type: Optional[str] = None,
) -> RosterAuditLog:
    """Append an immutable audit trail entry into the current transaction."""
    row = RosterAuditLog(
        id=uuid.uuid4(),
        company_id=company_id,
        actor_id=actor_id,
        employee_id=employee_id,
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        action=action,
        previous_values=json_safe(previous_values) if previous_values is not None else None,
        new_values=json_safe(new_values) if new_values is not None else None,
        reason=reason,
        exception_type=exception_type,
        correlation_id=get_current_correlation_id(),
        request_id=get_current_request_id(),
    )
    db.add(row)
    return row


async def enqueue_roster_notification(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    event_type: str,
    dedupe_key: str,
    recipient_user_ids: Sequence[uuid.UUID | str],
    title: str,
    body: str,
    link: str = "/rosters",
    category: str = "attendance",
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    actor_id: Optional[uuid.UUID] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Optional[uuid.UUID]:
    """Write an idempotent outbox record in the caller's DB transaction (R37)."""
    clean_recipients: list[str] = []
    seen: set[str] = set()
    for r in recipient_user_ids:
        if not r:
            continue
        try:
            u = str(uuid.UUID(str(r)))
        except (ValueError, TypeError):
            continue
        if u not in seen:
            seen.add(u)
            clean_recipients.append(u)

    if not clean_recipients:
        return None

    payload = {
        "title": title[:200],
        "body": body[:1000],
        "link": link[:500],
        "category": category,
        "entity_type": entity_type,
        "entity_id": str(entity_id) if entity_id is not None else None,
        "actor_id": str(actor_id) if actor_id is not None else None,
        "metadata": json_safe(metadata or {}),
    }

    row_id = uuid.uuid4()
    bind = getattr(db, "bind", None)
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "postgresql")
    if dialect_name == "postgresql":
        stmt = (
            pg_insert(RosterNotificationOutbox.__table__)
            .values(
                id=row_id,
                company_id=company_id,
                event_type=event_type[:64],
                dedupe_key=dedupe_key[:255],
                recipient_user_ids=clean_recipients,
                payload_json=payload,
                status="PENDING",
                attempts=0,
                next_retry_at=datetime.now(timezone.utc),
                correlation_id=get_current_correlation_id(),
            )
            .on_conflict_do_nothing(index_elements=["company_id", "dedupe_key"])
            .returning(RosterNotificationOutbox.__table__.c.id)
        )
        res = (await db.execute(stmt)).scalar_one_or_none()
        return res

    existing = (
        await db.execute(
            select(RosterNotificationOutbox.id).where(
                RosterNotificationOutbox.company_id == company_id,
                RosterNotificationOutbox.dedupe_key == dedupe_key[:255],
            )
        )
    ).scalar_one_or_none()
    if existing:
        return None
    db.add(
        RosterNotificationOutbox(
            id=row_id,
            company_id=company_id,
            event_type=event_type[:64],
            dedupe_key=dedupe_key[:255],
            recipient_user_ids=clean_recipients,
            payload_json=payload,
            status="PENDING",
            attempts=0,
            next_retry_at=datetime.now(timezone.utc),
            correlation_id=get_current_correlation_id(),
        )
    )
    return row_id


async def drain_roster_outbox(
    db: AsyncSession,
    *,
    batch_size: int = 100,
    company_id: Optional[uuid.UUID] = None,
) -> Dict[str, int]:
    """Process due RosterNotificationOutbox rows with tenant isolation & zero WhatsApp calls."""
    now = datetime.now(timezone.utc)
    conds = [
        or_(
            RosterNotificationOutbox.status == "PENDING",
            and_(RosterNotificationOutbox.status == "FAILED", RosterNotificationOutbox.attempts < 5),
        ),
        RosterNotificationOutbox.next_retry_at <= now,
    ]
    if company_id is not None:
        conds.append(RosterNotificationOutbox.company_id == company_id)

    stmt = (
        select(RosterNotificationOutbox)
        .where(and_(*conds))
        .order_by(RosterNotificationOutbox.created_at.asc())
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    stats = {"claimed": len(rows), "sent": 0, "skipped": 0, "failed": 0}
    if not rows:
        return stats

    # Group tenant membership lookups to verify recipient_user_ids strictly per company_id
    pairs_by_company: Dict[uuid.UUID, set[uuid.UUID]] = {}
    for row in rows:
        bucket = pairs_by_company.setdefault(row.company_id, set())
        for uid_raw in row.recipient_user_ids or ():
            try:
                bucket.add(uuid.UUID(str(uid_raw)))
            except (ValueError, TypeError):
                continue

    valid_users_by_company: Dict[uuid.UUID, set[uuid.UUID]] = {}
    for comp_id, uids in pairs_by_company.items():
        if not uids:
            valid_users_by_company[comp_id] = set()
            continue
        user_rows = (
            await db.execute(
                select(User.id).where(
                    User.id.in_(list(uids)),
                    User.company_id == comp_id,
                    User.is_active == True,  # noqa: E712
                    User.role != UserRole.SUPER_ADMIN,
                )
            )
        ).scalars().all()
        emp_user_rows = (
            await db.execute(
                select(Employee.user_id).where(
                    Employee.company_id == comp_id,
                    Employee.user_id.in_(list(uids)),
                    Employee.is_deleted == False,  # noqa: E712
                    Employee.is_active == True,  # noqa: E712
                )
            )
        ).scalars().all()
        valid_users_by_company[comp_id] = {u for u in user_rows if u} | {u for u in emp_user_rows if u}

    for row in rows:
        row.attempts = int(row.attempts or 0) + 1
        allowed_set = valid_users_by_company.get(row.company_id, set())
        filtered_uids: list[uuid.UUID] = []
        for raw_u in row.recipient_user_ids or ():
            try:
                parsed = uuid.UUID(str(raw_u))
                if parsed in allowed_set and parsed not in filtered_uids:
                    filtered_uids.append(parsed)
            except (ValueError, TypeError):
                continue

        if not filtered_uids:
            row.status = "SKIPPED"
            row.dispatched_at = now
            row.last_error = "No active same-tenant recipient users."
            stats["skipped"] += 1
            continue

        payload = row.payload_json or {}
        try:
            actor_raw = payload.get("actor_id")
            actor_uid = uuid.UUID(str(actor_raw)) if actor_raw else None
            await notify(
                db,
                company_id=row.company_id,
                recipient_ids=filtered_uids,
                type=row.event_type,
                category=str(payload.get("category") or "attendance"),
                module="roster",
                title=str(payload.get("title") or row.event_type),
                body=str(payload.get("body") or ""),
                link=str(payload.get("link") or "/rosters"),
                entity={
                    "type": payload.get("entity_type") or "roster",
                    "id": payload.get("entity_id"),
                },
                actor_id=actor_uid,
                metadata=payload.get("metadata") if isinstance(payload.get("metadata"), dict) else None,
                dedupe_key=row.dedupe_key,
                mandatory=True,
            )
            row.status = "SENT"
            row.dispatched_at = now
            row.last_error = None
            stats["sent"] += 1
        except Exception as exc:
            row.status = "FAILED"
            backoff_mins = min(60, 2 ** min(5, row.attempts))
            row.next_retry_at = now + timedelta(minutes=backoff_mins)
            row.last_error = str(exc)[:500]
            stats["failed"] += 1
            logger.warning("Roster outbox dispatch failed id=%s err=%s", row.id, exc)

    await db.flush()
    return stats


@dataclass(frozen=True)
class EffectiveRosterPolicy:
    """Resolved tenant/branch/department roster policy without silent mutations."""

    policy_id: uuid.UUID | None
    company_id: uuid.UUID
    shift_resolution_precedence: Tuple[str, ...]
    default_weekly_off_days: Optional[Tuple[int, ...]]
    weekly_off_mode: str
    allow_split_shifts: bool
    min_split_gap_minutes: int
    leave_conflict_mode: str
    post_publish_leave_action: str
    holiday_work_policy: str
    allow_shift_swaps: bool
    swap_requires_peer_consent: bool
    swap_requires_manager_approval: bool
    min_rest_hours_between_shifts: Optional[Decimal]
    max_daily_hours: Optional[Decimal]
    max_weekly_hours: Optional[Decimal]
    max_consecutive_working_days: Optional[int]
    allow_compliance_exception_override: bool
    enforce_min_staffing_on_publish: bool
    eligible_employment_types: Optional[Tuple[str, ...]]
    ot_calculation_mode: str
    require_ot_approval_for_payroll: bool
    weekend_ot_multiplier: Optional[Decimal]
    holiday_ot_multiplier: Optional[Decimal]
    night_premium_enabled: bool
    night_window_start: Optional[time]
    night_window_end: Optional[time]
    night_premium_calculation: str
    night_premium_rounding: str


def _policy_to_effective(company_id: uuid.UUID, p: Optional[RosterPolicy]) -> EffectiveRosterPolicy:
    if p is None:
        return EffectiveRosterPolicy(
            policy_id=None,
            company_id=company_id,
            shift_resolution_precedence=tuple(DEFAULT_SHIFT_PRECEDENCE),
            default_weekly_off_days=None,
            weekly_off_mode="FIXED",
            allow_split_shifts=False,
            min_split_gap_minutes=60,
            leave_conflict_mode="BLOCK",
            post_publish_leave_action="MARK_ON_LEAVE",
            holiday_work_policy="COMP_OFF",
            allow_shift_swaps=True,
            swap_requires_peer_consent=True,
            swap_requires_manager_approval=True,
            min_rest_hours_between_shifts=None,
            max_daily_hours=None,
            max_weekly_hours=None,
            max_consecutive_working_days=None,
            allow_compliance_exception_override=True,
            enforce_min_staffing_on_publish=False,
            eligible_employment_types=None,
            ot_calculation_mode="NET_HOURS",
            require_ot_approval_for_payroll=True,
            weekend_ot_multiplier=None,
            holiday_ot_multiplier=None,
            night_premium_enabled=True,
            night_window_start=None,
            night_window_end=None,
            night_premium_calculation="PERCENT_OF_BASIC",
            night_premium_rounding="HALF_UP",
        )
    prec = tuple(str(x).strip().upper() for x in (p.shift_resolution_precedence or DEFAULT_SHIFT_PRECEDENCE) if x)
    w_off = tuple(int(x) for x in p.default_weekly_off_days) if p.default_weekly_off_days is not None else None
    elig_types = (
        tuple(str(x).strip().upper() for x in p.eligible_employment_types if x)
        if p.eligible_employment_types
        else None
    )
    return EffectiveRosterPolicy(
        policy_id=p.id,
        company_id=company_id,
        shift_resolution_precedence=prec or tuple(DEFAULT_SHIFT_PRECEDENCE),
        default_weekly_off_days=w_off,
        weekly_off_mode=p.weekly_off_mode,
        allow_split_shifts=bool(p.allow_split_shifts),
        min_split_gap_minutes=int(p.min_split_gap_minutes or 0),
        leave_conflict_mode=p.leave_conflict_mode,
        post_publish_leave_action=p.post_publish_leave_action,
        holiday_work_policy=p.holiday_work_policy,
        allow_shift_swaps=bool(p.allow_shift_swaps),
        swap_requires_peer_consent=bool(p.swap_requires_peer_consent),
        swap_requires_manager_approval=bool(p.swap_requires_manager_approval),
        min_rest_hours_between_shifts=p.min_rest_hours_between_shifts,
        max_daily_hours=p.max_daily_hours,
        max_weekly_hours=p.max_weekly_hours,
        max_consecutive_working_days=p.max_consecutive_working_days,
        allow_compliance_exception_override=bool(p.allow_compliance_exception_override),
        enforce_min_staffing_on_publish=bool(p.enforce_min_staffing_on_publish),
        eligible_employment_types=elig_types,
        ot_calculation_mode=p.ot_calculation_mode,
        require_ot_approval_for_payroll=bool(p.require_ot_approval_for_payroll),
        weekend_ot_multiplier=p.weekend_ot_multiplier,
        holiday_ot_multiplier=p.holiday_ot_multiplier,
        night_premium_enabled=bool(p.night_premium_enabled),
        night_window_start=p.night_window_start,
        night_window_end=p.night_window_end,
        night_premium_calculation=p.night_premium_calculation,
        night_premium_rounding=p.night_premium_rounding,
    )


async def preload_roster_policies(
    db: AsyncSession, company_id: uuid.UUID
) -> Dict[Tuple[Optional[uuid.UUID], Optional[uuid.UUID]], EffectiveRosterPolicy]:
    """Load all active RosterPolicy tiers for a company in 1 query."""
    rows = list(
        (
            await db.execute(
                select(RosterPolicy).where(
                    RosterPolicy.company_id == company_id,
                    RosterPolicy.is_active == True,  # noqa: E712
                )
            )
        )
        .scalars()
        .all()
    )
    return {(r.branch_id, r.department_id): _policy_to_effective(company_id, r) for r in rows}


def select_policy_for_employee(
    policy_map: Dict[Tuple[Optional[uuid.UUID], Optional[uuid.UUID]], EffectiveRosterPolicy],
    company_id: uuid.UUID,
    *,
    branch_id: Optional[uuid.UUID] = None,
    department_id: Optional[uuid.UUID] = None,
) -> EffectiveRosterPolicy:
    """Resolve most specific policy: branch+dept -> dept -> branch -> org -> default."""
    for key in (
        (branch_id, department_id) if (branch_id and department_id) else None,
        (None, department_id) if department_id else None,
        (branch_id, None) if branch_id else None,
        (None, None),
    ):
        if key is not None and key in policy_map:
            return policy_map[key]
    return _policy_to_effective(company_id, None)


async def get_effective_roster_policy(
    db: AsyncSession,
    company_id: uuid.UUID,
    *,
    branch_id: Optional[uuid.UUID] = None,
    department_id: Optional[uuid.UUID] = None,
) -> EffectiveRosterPolicy:
    pmap = await preload_roster_policies(db, company_id)
    return select_policy_for_employee(pmap, company_id, branch_id=branch_id, department_id=department_id)


def evaluate_weekly_off_schedule(schedule: EmployeeWeeklyOffSchedule, target_date: date) -> bool:
    """Deterministically evaluate FIXED, ALTERNATING_WEEKS, or ROTATING_CYCLE weekly off."""
    wd = target_date.weekday()
    if schedule.pattern_type == "FIXED":
        return wd in {int(x) for x in (schedule.weekly_off_days or [])}

    cycle_weeks = max(1, int(schedule.cycle_weeks or 1))
    days_since_eff = max(0, (target_date - schedule.effective_from).days)
    week_idx = (days_since_eff // 7) % cycle_weeks
    cfg = schedule.rotation_config or {}

    if schedule.pattern_type == "ALTERNATING_WEEKS":
        week_key = f"week_{week_idx}"
        if week_key in cfg and isinstance(cfg[week_key], list):
            return wd in {int(x) for x in cfg[week_key]}
        if week_idx % 2 == 0:
            return wd in {int(x) for x in (schedule.weekly_off_days or [])}
        alt_days = cfg.get("alt_days")
        if isinstance(alt_days, list):
            return wd in {int(x) for x in alt_days}
        return wd in {int(x) for x in (schedule.weekly_off_days or [])}

    # ROTATING_CYCLE
    week_key = f"week_{week_idx}"
    if week_key in cfg and isinstance(cfg[week_key], list):
        return wd in {int(x) for x in cfg[week_key]}
    cycle_days = int(cfg.get("cycle_days") or (cycle_weeks * 7))
    if cycle_days >= 1 and isinstance(cfg.get("off_day_indices"), list):
        day_mod = days_since_eff % cycle_days
        return day_mod in {int(x) for x in cfg["off_day_indices"]}
    return wd in {int(x) for x in (schedule.weekly_off_days or [])}


def evaluate_employee_eligibility(
    emp: Employee,
    target_date: date,
    *,
    policy: Optional[EffectiveRosterPolicy] = None,
    exit_record: Optional[EmployeeExit] = None,
) -> Tuple[bool, Optional[str]]:
    """Verify employee is active, joined, not exited, and permitted by roster policy (R29/R36)."""
    if getattr(emp, "is_deleted", False):
        return False, "Employee record is deleted."
    if not getattr(emp, "is_active", True):
        return False, "Employee account is inactive."
    status_upper = (getattr(emp, "employment_status", "") or "").strip().upper()
    if status_upper in _INELIGIBLE_EMPLOYMENT_STATUSES:
        return False, f"Employee employment status '{emp.employment_status}' is not eligible for scheduling."
    joining_date = getattr(emp, "joining_date", None)
    if joining_date is not None and target_date < joining_date:
        return False, f"Date {target_date.isoformat()} precedes employee joining date {joining_date.isoformat()}."
    if exit_record is not None and not getattr(exit_record, "is_deleted", False):
        exit_status = (exit_record.status or "").strip().upper()
        if exit_status in _EXITED_BLOCKING_EXIT_STATUSES and exit_record.last_working_date is not None:
            if target_date > exit_record.last_working_date:
                return (
                    False,
                    f"Date {target_date.isoformat()} is after employee last working date {exit_record.last_working_date.isoformat()}.",
                )
    if policy is not None and policy.eligible_employment_types is not None:
        emp_type = (getattr(emp, "employment_type", "") or "").strip().upper()
        if emp_type and emp_type not in policy.eligible_employment_types:
            return False, f"Employment type '{emp.employment_type}' is excluded by company roster policy."
    return True, None


async def load_active_exit_map(
    db: AsyncSession, company_id: uuid.UUID, employee_ids: Sequence[uuid.UUID]
) -> Dict[uuid.UUID, EmployeeExit]:
    if not employee_ids:
        return {}
    rows = list(
        (
            await db.execute(
                select(EmployeeExit)
                .where(
                    EmployeeExit.company_id == company_id,
                    EmployeeExit.employee_id.in_(list(employee_ids)),
                    EmployeeExit.is_deleted == False,  # noqa: E712
                    EmployeeExit.status.in_(list(_EXITED_BLOCKING_EXIT_STATUSES)),
                )
                .order_by(EmployeeExit.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    out: Dict[uuid.UUID, EmployeeExit] = {}
    for r in rows:
        out.setdefault(r.employee_id, r)
    return out


class RosterComplianceEngine:
    """Validates minimum rest period, daily/weekly hour limits, consecutive working days, and staffing rules."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    @staticmethod
    def compute_interval_utc(
        shift_date: date,
        start_t: time,
        end_t: time,
        tz: ZoneInfo,
    ) -> Tuple[datetime, datetime, int, bool]:
        is_overnight = end_t <= start_t
        local_start = shift_start_datetime(shift_date, start_t, tz)
        local_end = shift_end_datetime(shift_date, start_t, end_t, is_overnight, tz)
        start_utc = to_utc(local_start)
        end_utc = to_utc(local_end)
        gross_mins = max(0, int(round(elapsed_seconds(start_utc, end_utc) / 60.0)))
        return start_utc, end_utc, gross_mins, is_overnight

    async def validate_employee_day_compliance(
        self,
        *,
        company_id: uuid.UUID,
        employee: Employee,
        shift_date: date,
        start_t: Optional[time],
        end_t: Optional[time],
        break_minutes: int,
        shift_type: ShiftType,
        policy: EffectiveRosterPolicy,
        tz: ZoneInfo,
        exclude_entry_id: Optional[uuid.UUID] = None,
        allow_override: bool = False,
        override_reason: Optional[str] = None,
        actor_claims: Optional[dict] = None,
        actor_id: Optional[uuid.UUID] = None,
        extra_candidate_entries: Optional[List[Tuple[date, datetime, datetime, int]]] = None,
    ) -> List[Dict[str, Any]]:
        """Evaluate R26 (min rest), R27 (max daily/weekly hours), and R28 (max consecutive days)."""
        if shift_type in _OFF_SHIFT_TYPES or start_t is None or end_t is None:
            return []

        has_limits = any(
            [
                policy.min_rest_hours_between_shifts is not None,
                policy.max_daily_hours is not None,
                policy.max_weekly_hours is not None,
                policy.max_consecutive_working_days is not None,
            ]
        )
        if not has_limits:
            return []

        cand_start_utc, cand_end_utc, gross_mins, _ = self.compute_interval_utc(shift_date, start_t, end_t, tz)
        net_mins = max(0, gross_mins - max(0, int(break_minutes or 0)))
        cand_hours = Decimal(net_mins) / Decimal(60)

        consec_span = max(2, int(policy.max_consecutive_working_days or 1) + 2)
        week_start = shift_date - timedelta(days=shift_date.weekday())
        week_end = week_start + timedelta(days=6)
        q_start = min(week_start, shift_date - timedelta(days=consec_span))
        q_end = max(week_end, shift_date + timedelta(days=consec_span))

        conds = [
            ShiftPlanEntry.company_id == company_id,
            ShiftPlanEntry.employee_id == employee.id,
            ShiftPlanEntry.shift_date >= q_start,
            ShiftPlanEntry.shift_date <= q_end,
            ShiftPlanEntry.cancelled_at.is_(None),
            cast(ShiftPlan.status, String).in_([ShiftPlanStatus.PUBLISHED.value, ShiftPlanStatus.LOCKED.value]),
            cast(ShiftPlanEntry.approval_status, String) == EntryApprovalStatus.APPROVED.value,
        ]
        if exclude_entry_id is not None:
            conds.append(ShiftPlanEntry.id != exclude_entry_id)

        existing_rows = list(
            (
                await self.db.execute(
                    select(ShiftPlanEntry)
                    .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                    .where(and_(*conds))
                )
            )
            .scalars()
            .all()
        )
        # Load shifts for rows lacking cached effective_start_utc/end_utc
        missing_shift_ids = {
            r.shift_id for r in existing_rows if r.shift_id and (r.effective_start_utc is None or r.start_time is None)
        }
        shift_map: Dict[uuid.UUID, Shift] = {}
        if missing_shift_ids:
            for sh in (
                await self.db.execute(
                    select(Shift).where(Shift.company_id == company_id, Shift.id.in_(list(missing_shift_ids)))
                )
            ).scalars().all():
                shift_map[sh.id] = sh

        # Build working intervals map
        intervals_by_date: Dict[date, List[Tuple[datetime, datetime, int]]] = {}
        for r in existing_rows:
            if r.shift_type in _OFF_SHIFT_TYPES:
                continue
            r_start_u = r.effective_start_utc
            r_end_u = r.effective_end_utc
            r_net_m = r.scheduled_net_minutes
            if r_start_u is None or r_end_u is None:
                sh = shift_map.get(r.shift_id) if r.shift_id else None
                st = r.start_time or (sh.start_time if sh else None)
                et = r.end_time or (sh.end_time if sh else None)
                if st is None or et is None:
                    continue
                r_start_u, r_end_u, g_m, _ = self.compute_interval_utc(r.shift_date, st, et, tz)
                b_m = (
                    r.break_duration_minutes
                    if r.break_duration_minutes is not None
                    else (sh.break_duration_minutes if sh else 0)
                )
                r_net_m = max(0, g_m - int(b_m or 0))
            elif r_net_m is None:
                g_m = max(0, int(round(elapsed_seconds(r_start_u, r_end_u) / 60.0)))
                r_net_m = max(0, g_m - int(r.break_duration_minutes or 0))
            intervals_by_date.setdefault(r.shift_date, []).append((r_start_u, r_end_u, int(r_net_m)))

        for c_date, cs_u, ce_u, c_net_m in extra_candidate_entries or ():
            intervals_by_date.setdefault(c_date, []).append((cs_u, ce_u, int(c_net_m)))

        violations: List[Dict[str, Any]] = []

        # R26: Minimum rest hours between shifts (check neighboring shifts around [cand_start_utc, cand_end_utc])
        if policy.min_rest_hours_between_shifts is not None:
            min_rest_sec = float(policy.min_rest_hours_between_shifts) * 3600.0
            for d_check in (shift_date - timedelta(days=1), shift_date, shift_date + timedelta(days=1)):
                for s_u, e_u, _ in intervals_by_date.get(d_check, []):
                    if e_u <= cand_start_utc:
                        gap_sec = elapsed_seconds(e_u, cand_start_utc)
                        if gap_sec < min_rest_sec:
                            violations.append(
                                {
                                    "code": "MIN_REST_VIOLATION",
                                    "message": (
                                        f"Rest period before {shift_date} is {round(gap_sec / 3600.0, 2)}h, "
                                        f"below required minimum {policy.min_rest_hours_between_shifts}h."
                                    ),
                                    "actual_hours": round(gap_sec / 3600.0, 2),
                                    "limit_hours": str(policy.min_rest_hours_between_shifts),
                                }
                            )
                    elif cand_end_utc <= s_u:
                        gap_sec = elapsed_seconds(cand_end_utc, s_u)
                        if gap_sec < min_rest_sec:
                            violations.append(
                                {
                                    "code": "MIN_REST_VIOLATION",
                                    "message": (
                                        f"Rest period after {shift_date} is {round(gap_sec / 3600.0, 2)}h, "
                                        f"below required minimum {policy.min_rest_hours_between_shifts}h."
                                    ),
                                    "actual_hours": round(gap_sec / 3600.0, 2),
                                    "limit_hours": str(policy.min_rest_hours_between_shifts),
                                }
                            )

        # R27a: Daily working hours limit
        if policy.max_daily_hours is not None:
            same_day_mins = sum(nm for _, _, nm in intervals_by_date.get(shift_date, [])) + net_mins
            same_day_hours = (Decimal(same_day_mins) / Decimal(60)).quantize(Decimal("0.01"))
            if same_day_hours > policy.max_daily_hours:
                violations.append(
                    {
                        "code": "MAX_DAILY_HOURS_EXCEEDED",
                        "message": f"Daily hours {same_day_hours}h on {shift_date} exceed limit {policy.max_daily_hours}h.",
                        "actual_hours": str(same_day_hours),
                        "limit_hours": str(policy.max_daily_hours),
                    }
                )

        # R27b: Weekly working hours limit
        if policy.max_weekly_hours is not None:
            weekly_mins = net_mins
            cur = week_start
            while cur <= week_end:
                weekly_mins += sum(nm for _, _, nm in intervals_by_date.get(cur, []))
                cur += timedelta(days=1)
            weekly_hours = (Decimal(weekly_mins) / Decimal(60)).quantize(Decimal("0.01"))
            if weekly_hours > policy.max_weekly_hours:
                violations.append(
                    {
                        "code": "MAX_WEEKLY_HOURS_EXCEEDED",
                        "message": f"Weekly hours {weekly_hours}h for week starting {week_start} exceed limit {policy.max_weekly_hours}h.",
                        "actual_hours": str(weekly_hours),
                        "limit_hours": str(policy.max_weekly_hours),
                    }
                )

        # R28: Consecutive working days limit
        if policy.max_consecutive_working_days is not None:
            max_consec = int(policy.max_consecutive_working_days)
            streak = 1
            back = shift_date - timedelta(days=1)
            while back >= q_start and intervals_by_date.get(back):
                streak += 1
                back -= timedelta(days=1)
            fwd = shift_date + timedelta(days=1)
            while fwd <= q_end and intervals_by_date.get(fwd):
                streak += 1
                fwd += timedelta(days=1)
            if streak > max_consec:
                violations.append(
                    {
                        "code": "MAX_CONSECUTIVE_DAYS_EXCEEDED",
                        "message": f"Consecutive working streak of {streak} day(s) exceeds limit {max_consec} day(s).",
                        "actual_days": streak,
                        "limit_days": max_consec,
                    }
                )

        if not violations:
            return []

        if allow_override:
            if not policy.allow_compliance_exception_override:
                raise AppException(
                    message=violations[0]["message"],
                    status_code=422,
                    errors={"compliance_violations": violations},
                )
            if not (override_reason and override_reason.strip()):
                raise AppException(
                    message="Explicit exception reason is required to override compliance limits.",
                    status_code=400,
                    errors={"compliance_violations": violations},
                )
            if actor_claims is not None and not is_org_wide_roster_operator(actor_claims):
                raise AppException(
                    message="Only authorized HR Admins or Organization Owners may grant working-hour/rest exception overrides.",
                    status_code=403,
                    errors={"compliance_violations": violations},
                )
            record_roster_audit(
                self.db,
                company_id=company_id,
                actor_id=actor_id,
                employee_id=employee.id,
                entity_type="roster_compliance",
                entity_id=str(employee.id),
                action="COMPLIANCE_EXCEPTION_GRANTED",
                new_values={"shift_date": shift_date.isoformat(), "violations": violations},
                reason=override_reason.strip(),
                exception_type=",".join(v["code"] for v in violations),
            )
            return violations

        raise AppException(
            message=violations[0]["message"],
            status_code=409,
            errors={"compliance_violations": violations},
        )

    async def evaluate_staffing_requirements(
        self,
        company_id: uuid.UUID,
        *,
        start_date: date,
        end_date: date,
        plan_id: Optional[uuid.UUID] = None,
        extra_entries: Optional[List[ShiftPlanEntry]] = None,
    ) -> Dict[str, Any]:
        """Evaluate minimum and maximum staffing coverage per day/department/branch/shift (R30)."""
        rules = list(
            (
                await self.db.execute(
                    select(RosterStaffingRule).where(
                        RosterStaffingRule.company_id == company_id,
                        RosterStaffingRule.is_active == True,  # noqa: E712
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rules:
            return {"evaluated_rules": 0, "breaches": [], "blocking_breaches": 0, "understaffed": 0, "overstaffed": 0}

        conds = [
            ShiftPlanEntry.company_id == company_id,
            ShiftPlanEntry.shift_date >= start_date,
            ShiftPlanEntry.shift_date <= end_date,
            ShiftPlanEntry.cancelled_at.is_(None),
            ~cast(ShiftPlanEntry.shift_type, String).in_([s.value for s in _OFF_SHIFT_TYPES]),
        ]
        if plan_id is not None:
            conds.append(
                or_(
                    ShiftPlanEntry.plan_id == plan_id,
                    and_(
                        cast(ShiftPlan.status, String).in_([ShiftPlanStatus.PUBLISHED.value, ShiftPlanStatus.LOCKED.value]),
                        cast(ShiftPlanEntry.approval_status, String) == EntryApprovalStatus.APPROVED.value,
                    ),
                )
            )
        else:
            conds.append(
                and_(
                    cast(ShiftPlan.status, String).in_([ShiftPlanStatus.PUBLISHED.value, ShiftPlanStatus.LOCKED.value]),
                    cast(ShiftPlanEntry.approval_status, String) == EntryApprovalStatus.APPROVED.value,
                )
            )

        rows = (
            await self.db.execute(
                select(ShiftPlanEntry, Employee)
                .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                .join(Employee, ShiftPlanEntry.employee_id == Employee.id)
                .where(and_(*conds))
            )
        ).all()

        seen_entry_ids = {entry.id for entry, _ in rows}
        emp_ids_needed = {e.employee_id for e in (extra_entries or []) if e.id not in seen_entry_ids}
        extra_emp_map: Dict[uuid.UUID, Employee] = {}
        if emp_ids_needed:
            for e_obj in (
                await self.db.execute(select(Employee).where(Employee.company_id == company_id, Employee.id.in_(list(emp_ids_needed))))
            ).scalars().all():
                extra_emp_map[e_obj.id] = e_obj

        combined: List[Tuple[ShiftPlanEntry, Employee]] = list(rows)
        for ex in extra_entries or []:
            if ex.id not in seen_entry_ids and ex.employee_id in extra_emp_map and ex.shift_type not in _OFF_SHIFT_TYPES:
                combined.append((ex, extra_emp_map[ex.employee_id]))

        breaches: List[Dict[str, Any]] = []
        blocking = 0
        understaffed = 0
        overstaffed = 0

        cur = start_date
        while cur <= end_date:
            dow = cur.weekday()
            day_items = [(entry, emp) for entry, emp in combined if entry.shift_date == cur]
            for rule in rules:
                if rule.day_of_week is not None and int(rule.day_of_week) != dow:
                    continue
                matched_emps: set[uuid.UUID] = set()
                for entry, emp in day_items:
                    if rule.department_id is not None and emp.department_id != rule.department_id:
                        continue
                    if rule.department is not None and (emp.department or "").strip().lower() != rule.department.strip().lower():
                        continue
                    if rule.branch_id is not None and emp.branch_id != rule.branch_id:
                        continue
                    if rule.designation is not None and (emp.designation or "").strip().lower() != rule.designation.strip().lower():
                        continue
                    if rule.shift_id is not None and entry.shift_id != rule.shift_id:
                        continue
                    matched_emps.add(emp.id)
                headcount = len(matched_emps)
                if headcount < int(rule.min_staff):
                    understaffed += 1
                    if rule.block_on_breach:
                        blocking += 1
                    breaches.append(
                        {
                            "rule_id": str(rule.id),
                            "date": cur.isoformat(),
                            "breach_type": "UNDERSTAFFED",
                            "actual_staff": headcount,
                            "min_staff": int(rule.min_staff),
                            "max_staff": rule.max_staff,
                            "target_staff": rule.target_staff,
                            "blocking": bool(rule.block_on_breach),
                            "department": rule.department,
                        }
                    )
                elif rule.max_staff is not None and headcount > int(rule.max_staff):
                    overstaffed += 1
                    if rule.block_on_breach:
                        blocking += 1
                    breaches.append(
                        {
                            "rule_id": str(rule.id),
                            "date": cur.isoformat(),
                            "breach_type": "OVERSTAFFED",
                            "actual_staff": headcount,
                            "min_staff": int(rule.min_staff),
                            "max_staff": int(rule.max_staff),
                            "target_staff": rule.target_staff,
                            "blocking": bool(rule.block_on_breach),
                            "department": rule.department,
                        }
                    )
            cur += timedelta(days=1)

        return {
            "evaluated_rules": len(rules),
            "breaches": breaches,
            "blocking_breaches": blocking,
            "understaffed": understaffed,
            "overstaffed": overstaffed,
        }


class ShiftSwapService:
    """Atomic, double-consent & compliance-validated shift swap workflow (R25)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def create_swap_request(
        self,
        *,
        company_id: uuid.UUID,
        requester_user_id: uuid.UUID,
        requester_entry_id: uuid.UUID,
        target_employee_id: uuid.UUID,
        target_entry_id: uuid.UUID,
        reason: str,
        idempotency_key: Optional[str] = None,
    ) -> ShiftSwapRequest:
        req_emp = (
            await self.db.execute(
                select(Employee).where(
                    Employee.company_id == company_id,
                    Employee.user_id == requester_user_id,
                    Employee.is_deleted == False,  # noqa: E712
                )
            )
        ).scalars().first()
        if not req_emp:
            raise AppException(message="Employee profile not found.", status_code=404)

        if idempotency_key:
            existing = (
                await self.db.execute(
                    select(ShiftSwapRequest).where(
                        ShiftSwapRequest.company_id == company_id,
                        ShiftSwapRequest.requester_employee_id == req_emp.id,
                        ShiftSwapRequest.idempotency_key == idempotency_key.strip()[:128],
                    )
                )
            ).scalars().first()
            if existing:
                return existing

        policy = await get_effective_roster_policy(
            self.db, company_id, branch_id=req_emp.branch_id, department_id=req_emp.department_id
        )
        if not policy.allow_shift_swaps:
            raise AppException(message="Shift swapping is disabled by company roster policy.", status_code=403)

        if target_employee_id == req_emp.id:
            raise AppException(message="Cannot swap a shift with yourself.", status_code=400)
        if requester_entry_id == target_entry_id:
            raise AppException(message="Requester and target roster entries must be different.", status_code=400)

        entries = list(
            (
                await self.db.execute(
                    select(ShiftPlanEntry)
                    .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                    .where(
                        ShiftPlanEntry.company_id == company_id,
                        ShiftPlan.company_id == company_id,
                        ShiftPlanEntry.id.in_([requester_entry_id, target_entry_id]),
                        ShiftPlanEntry.cancelled_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        entry_map = {e.id: e for e in entries}
        req_entry = entry_map.get(requester_entry_id)
        tgt_entry = entry_map.get(target_entry_id)
        if not req_entry or not tgt_entry:
            raise AppException(message="One or both roster entries do not exist in this company.", status_code=404)
        if req_entry.employee_id != req_emp.id:
            raise AppException(message="You may only request swaps for your own scheduled shifts.", status_code=403)
        if tgt_entry.employee_id != target_employee_id:
            raise AppException(message="Target roster entry does not belong to target_employee_id.", status_code=400)
        if not req_entry.is_published_active or not tgt_entry.is_published_active:
            raise AppException(message="Both shifts must belong to published active rosters to swap.", status_code=409)
        if req_entry.shift_type in _OFF_SHIFT_TYPES or tgt_entry.shift_type in _OFF_SHIFT_TYPES:
            raise AppException(message="Cannot swap OFF, weekly off, holiday, or leave entries.", status_code=409)

        tgt_emp = (
            await self.db.execute(
                select(Employee).where(
                    Employee.company_id == company_id,
                    Employee.id == target_employee_id,
                    Employee.is_deleted == False,  # noqa: E712
                )
            )
        ).scalars().first()
        if not tgt_emp:
            raise AppException(message="Target employee not found in this company.", status_code=404)

        exit_map = await load_active_exit_map(self.db, company_id, [req_emp.id, tgt_emp.id])
        for emp_obj, check_dt in ((req_emp, tgt_entry.shift_date), (tgt_emp, req_entry.shift_date)):
            ok, msg = evaluate_employee_eligibility(
                emp_obj, check_dt, policy=policy, exit_record=exit_map.get(emp_obj.id)
            )
            if not ok:
                raise AppException(message=msg or "Employee ineligible for swap date.", status_code=422)

        dup = (
            await self.db.execute(
                select(ShiftSwapRequest.id).where(
                    ShiftSwapRequest.company_id == company_id,
                    ShiftSwapRequest.requester_entry_id == req_entry.id,
                    ShiftSwapRequest.target_entry_id == tgt_entry.id,
                    ShiftSwapRequest.status.in_(["PENDING_PEER", "PENDING_APPROVAL"]),
                )
            )
        ).scalar_one_or_none()
        if dup:
            raise AppException(message="An active swap request for these entries already exists.", status_code=409)

        needs_peer = bool(policy.swap_requires_peer_consent)
        swap = ShiftSwapRequest(
            id=uuid.uuid4(),
            company_id=company_id,
            requester_employee_id=req_emp.id,
            target_employee_id=tgt_emp.id,
            requester_entry_id=req_entry.id,
            target_entry_id=tgt_entry.id,
            requester_shift_date=req_entry.shift_date,
            target_shift_date=tgt_entry.shift_date,
            requester_shift_id=req_entry.shift_id,
            target_shift_id=tgt_entry.shift_id,
            reason=reason.strip(),
            peer_consent_status="PENDING" if needs_peer else "NOT_REQUIRED",
            status="PENDING_PEER" if needs_peer else "PENDING_APPROVAL",
            idempotency_key=idempotency_key.strip()[:128] if idempotency_key else None,
            correlation_id=get_current_correlation_id(),
        )
        self.db.add(swap)
        await self.db.flush()

        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=requester_user_id,
            employee_id=req_emp.id,
            entity_type="shift_swap_request",
            entity_id=str(swap.id),
            action="SWAP_REQUESTED",
            new_values={
                "requester_employee_id": str(req_emp.id),
                "target_employee_id": str(tgt_emp.id),
                "requester_shift_date": req_entry.shift_date.isoformat(),
                "target_shift_date": tgt_entry.shift_date.isoformat(),
                "status": swap.status,
            },
            reason=reason.strip(),
        )
        if tgt_emp.user_id:
            await enqueue_roster_notification(
                self.db,
                company_id=company_id,
                event_type="roster.swap.requested",
                dedupe_key=f"swap_req:{swap.id}",
                recipient_user_ids=[tgt_emp.user_id],
                title="Shift Swap Request Received",
                body=f"{req_emp.first_name} requested to swap {req_entry.shift_date} with your shift on {tgt_entry.shift_date}.",
                link="/rosters/swaps",
                category="approvals",
                entity_type="shift_swap_request",
                entity_id=str(swap.id),
                actor_id=requester_user_id,
            )

        await self.db.commit()
        await self.db.refresh(swap)
        return swap

    async def respond_peer_consent(
        self,
        *,
        swap_id: uuid.UUID,
        company_id: uuid.UUID,
        target_user_id: uuid.UUID,
        accept: bool,
        note: Optional[str] = None,
    ) -> ShiftSwapRequest:
        swap = (
            await self.db.execute(
                select(ShiftSwapRequest)
                .where(ShiftSwapRequest.id == swap_id, ShiftSwapRequest.company_id == company_id)
                .with_for_update()
            )
        ).scalars().first()
        if not swap:
            raise AppException(message="Shift swap request not found.", status_code=404)

        tgt_emp = (
            await self.db.execute(
                select(Employee).where(
                    Employee.id == swap.target_employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,  # noqa: E712
                )
            )
        ).scalars().first()
        if not tgt_emp or tgt_emp.user_id != target_user_id:
            raise AppException(message="Only the target swap colleague can accept or decline peer consent.", status_code=403)
        if swap.status != "PENDING_PEER":
            raise AppException(message=f"Swap request cannot be responded to in status '{swap.status}'.", status_code=409)

        now = datetime.now(timezone.utc)
        swap.peer_responded_at = now
        swap.version = int(swap.version or 1) + 1
        if accept:
            swap.peer_consent_status = "ACCEPTED"
            swap.status = "PENDING_APPROVAL"
            action_name = "SWAP_PEER_ACCEPTED"
        else:
            swap.peer_consent_status = "DECLINED"
            swap.status = "REJECTED"
            swap.reviewed_at = now
            swap.review_note = (note or "Declined by peer").strip()
            action_name = "SWAP_PEER_DECLINED"

        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=target_user_id,
            employee_id=tgt_emp.id,
            entity_type="shift_swap_request",
            entity_id=str(swap.id),
            action=action_name,
            new_values={"status": swap.status, "peer_consent_status": swap.peer_consent_status},
            reason=note,
        )
        req_emp = (
            await self.db.execute(select(Employee).where(Employee.id == swap.requester_employee_id))
        ).scalars().first()
        if req_emp and req_emp.user_id:
            await enqueue_roster_notification(
                self.db,
                company_id=company_id,
                event_type=f"roster.swap.peer_{'accepted' if accept else 'declined'}",
                dedupe_key=f"swap_peer:{swap.id}:{swap.peer_consent_status}",
                recipient_user_ids=[req_emp.user_id],
                title=f"Peer {'Accepted' if accept else 'Declined'} Shift Swap",
                body=f"{tgt_emp.first_name} {'accepted' if accept else 'declined'} your swap request.",
                link="/rosters/swaps",
                category="approvals",
                entity_type="shift_swap_request",
                entity_id=str(swap.id),
                actor_id=target_user_id,
            )

        await self.db.commit()
        await self.db.refresh(swap)
        return swap

    async def approve_swap_request(
        self,
        *,
        swap_id: uuid.UUID,
        company_id: uuid.UUID,
        reviewer_user_id: uuid.UUID,
        reviewer_claims: dict,
        note: Optional[str] = None,
    ) -> ShiftSwapRequest:
        swap = (
            await self.db.execute(
                select(ShiftSwapRequest)
                .where(ShiftSwapRequest.id == swap_id, ShiftSwapRequest.company_id == company_id)
                .with_for_update()
            )
        ).scalars().first()
        if not swap:
            raise AppException(message="Shift swap request not found.", status_code=404)
        if swap.status == "PENDING_PEER":
            raise AppException(message="Peer colleague consent is required before approval.", status_code=409)
        if swap.status != "PENDING_APPROVAL":
            raise AppException(message=f"Swap request cannot be approved in status '{swap.status}'.", status_code=409)

        # Lock employees and entries in deterministic UUID order to eliminate deadlocks
        emp_ids = sorted([swap.requester_employee_id, swap.target_employee_id])
        emps = list(
            (
                await self.db.execute(
                    select(Employee)
                    .where(Employee.company_id == company_id, Employee.id.in_(emp_ids))
                    .order_by(Employee.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        emp_map = {e.id: e for e in emps}
        req_emp = emp_map.get(swap.requester_employee_id)
        tgt_emp = emp_map.get(swap.target_employee_id)
        if not req_emp or not tgt_emp:
            raise AppException(message="Swap employees not found.", status_code=404)

        if req_emp.user_id == reviewer_user_id or tgt_emp.user_id == reviewer_user_id:
            raise AppException(message="Maker-checker violation: swap participants cannot approve their own swap.", status_code=403)

        if not is_org_wide_roster_operator(reviewer_claims):
            await assert_manager_team_scope(self.db, company_id, reviewer_claims, req_emp.id)
            await assert_manager_team_scope(self.db, company_id, reviewer_claims, tgt_emp.id)

        entry_ids = sorted([swap.requester_entry_id, swap.target_entry_id])
        entries = list(
            (
                await self.db.execute(
                    select(ShiftPlanEntry)
                    .where(ShiftPlanEntry.company_id == company_id, ShiftPlanEntry.id.in_(entry_ids))
                    .order_by(ShiftPlanEntry.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        entry_map = {e.id: e for e in entries}
        req_entry = entry_map.get(swap.requester_entry_id)
        tgt_entry = entry_map.get(swap.target_entry_id)
        if not req_entry or not tgt_entry or req_entry.cancelled_at or tgt_entry.cancelled_at:
            raise AppException(message="Swap target roster entry is missing or cancelled.", status_code=409)

        # Payroll & plan locks check
        for d_check in {req_entry.shift_date, tgt_entry.shift_date}:
            await assert_attendance_period_editable(self.db, company_id, d_check, canonical_roster_role(reviewer_claims))

        plans = {
            p.id: p
            for p in (
                await self.db.execute(
                    select(ShiftPlan)
                    .where(ShiftPlan.company_id == company_id, ShiftPlan.id.in_(list({req_entry.plan_id, tgt_entry.plan_id})))
                    .order_by(ShiftPlan.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        }
        for plan in plans.values():
            if plan.status in (ShiftPlanStatus.LOCKED, ShiftPlanStatus.ARCHIVED):
                raise AppException(message=f"Roster plan is locked/archived ({plan.status.value}) and cannot swap.", status_code=409)

        # Validate approved full-day leave conflicts on swapped dates
        leave_rows = (
            await self.db.execute(
                select(LeaveRequest.employee_id, LeaveRequest.start_date, LeaveRequest.end_date, LeaveRequest.duration_type)
                .where(
                    LeaveRequest.employee_id.in_(emp_ids),
                    func.upper(LeaveRequest.status) == "APPROVED",
                    LeaveRequest.start_date <= max(req_entry.shift_date, tgt_entry.shift_date),
                    LeaveRequest.end_date >= min(req_entry.shift_date, tgt_entry.shift_date),
                )
            )
        ).all()
        for l_emp, ls, le, dur in leave_rows:
            d_target = tgt_entry.shift_date if l_emp == req_emp.id else req_entry.shift_date
            if ls <= d_target <= le and (dur or "FULL_DAY").upper() == "FULL_DAY":
                raise AppException(message=f"Employee {l_emp} has approved full-day leave on {d_target}.", status_code=409)

        # Validate compliance (rest/max hours/consecutive days) after swap
        comp_tz = await get_company_tz(self.db, str(company_id))
        req_tz = await get_employee_tz(self.db, req_emp, fallback_company_tz=comp_tz)
        tgt_tz = await get_employee_tz(self.db, tgt_emp, fallback_company_tz=comp_tz)
        policy = await get_effective_roster_policy(self.db, company_id, branch_id=req_emp.branch_id, department_id=req_emp.department_id)

        comp_eng = RosterComplianceEngine(self.db)
        shifts_map: Dict[uuid.UUID, Shift] = {}
        s_ids = [sid for sid in (req_entry.shift_id, tgt_entry.shift_id) if sid]
        if s_ids:
            for sh in (
                await self.db.execute(select(Shift).where(Shift.company_id == company_id, Shift.id.in_(s_ids)))
            ).scalars().all():
                shifts_map[sh.id] = sh

        def _times(entry: ShiftPlanEntry) -> Tuple[Optional[time], Optional[time], int]:
            sh = shifts_map.get(entry.shift_id) if entry.shift_id else None
            st = entry.start_time or (sh.start_time if sh else None)
            et = entry.end_time or (sh.end_time if sh else None)
            bm = entry.break_duration_minutes if entry.break_duration_minutes is not None else (sh.break_duration_minutes if sh else 0)
            return st, et, int(bm or 0)

        req_st, req_et, req_bm = _times(req_entry)
        tgt_st, tgt_et, tgt_bm = _times(tgt_entry)
        await comp_eng.validate_employee_day_compliance(
            company_id=company_id,
            employee=req_emp,
            shift_date=tgt_entry.shift_date,
            start_t=tgt_st,
            end_t=tgt_et,
            break_minutes=tgt_bm,
            shift_type=tgt_entry.shift_type,
            policy=policy,
            tz=req_tz,
            exclude_entry_id=req_entry.id if req_entry.shift_date == tgt_entry.shift_date else None,
        )
        await comp_eng.validate_employee_day_compliance(
            company_id=company_id,
            employee=tgt_emp,
            shift_date=req_entry.shift_date,
            start_t=req_st,
            end_t=req_et,
            break_minutes=req_bm,
            shift_type=req_entry.shift_type,
            policy=policy,
            tz=tgt_tz,
            exclude_entry_id=tgt_entry.id if req_entry.shift_date == tgt_entry.shift_date else None,
        )

        # Perform atomic swap cleanly across both entries
        prev_req = {"shift_id": str(req_entry.shift_id), "employee_id": str(req_entry.employee_id), "shift_date": req_entry.shift_date.isoformat()}
        prev_tgt = {"shift_id": str(tgt_entry.shift_id), "employee_id": str(tgt_entry.employee_id), "shift_date": tgt_entry.shift_date.isoformat()}

        if req_entry.shift_date == tgt_entry.shift_date:
            # Swap shift metadata/timings in place (no unique index collision)
            swap_fields = (
                "shift_id",
                "shift_version_id",
                "shift_code",
                "shift_name",
                "shift_type",
                "start_time",
                "end_time",
                "is_overnight",
                "break_duration_minutes",
                "scheduled_gross_minutes",
                "scheduled_net_minutes",
                "night_premium_percent",
                "work_location",
            )
            for fname in swap_fields:
                v_req = getattr(req_entry, fname)
                v_tgt = getattr(tgt_entry, fname)
                setattr(req_entry, fname, v_tgt)
                setattr(tgt_entry, fname, v_req)
            if req_st and req_et:
                ts_u, te_u, _, _ = comp_eng.compute_interval_utc(tgt_entry.shift_date, req_st, req_et, tgt_tz)
                tgt_entry.effective_start_utc, tgt_entry.effective_end_utc = ts_u, te_u
            if tgt_st and tgt_et:
                rs_u, re_u, _, _ = comp_eng.compute_interval_utc(req_entry.shift_date, tgt_st, tgt_et, req_tz)
                req_entry.effective_start_utc, req_entry.effective_end_utc = rs_u, re_u
        else:
            # Check neither already has an active/same-plan entry on the opposite date
            conflicts = (
                await self.db.execute(
                    select(ShiftPlanEntry.id).where(
                        ShiftPlanEntry.company_id == company_id,
                        ShiftPlanEntry.cancelled_at.is_(None),
                        ShiftPlanEntry.id.notin_([req_entry.id, tgt_entry.id]),
                        or_(
                            and_(
                                ShiftPlanEntry.employee_id == req_emp.id,
                                ShiftPlanEntry.shift_date == tgt_entry.shift_date,
                                ShiftPlanEntry.plan_id == tgt_entry.plan_id,
                            ),
                            and_(
                                ShiftPlanEntry.employee_id == tgt_emp.id,
                                ShiftPlanEntry.shift_date == req_entry.shift_date,
                                ShiftPlanEntry.plan_id == req_entry.plan_id,
                            ),
                        ),
                    )
                )
            ).all()
            if conflicts:
                raise AppException(
                    message="Atomic swap blocked: an employee already has an entry in the target plan/date.",
                    status_code=409,
                )
            req_entry.employee_id = tgt_emp.id
            tgt_entry.employee_id = req_emp.id

        now = datetime.now(timezone.utc)
        req_entry.swap_request_id = swap.id
        tgt_entry.swap_request_id = swap.id
        req_entry.updated_by = reviewer_user_id
        tgt_entry.updated_by = reviewer_user_id
        req_entry.version = int(req_entry.version or 1) + 1
        tgt_entry.version = int(tgt_entry.version or 1) + 1

        swap.status = "APPROVED"
        swap.reviewed_by = reviewer_user_id
        swap.reviewed_at = now
        swap.review_note = note
        swap.version = int(swap.version or 1) + 1

        # Sequential plan revisions
        for pid, plan in plans.items():
            max_rev = (
                await self.db.execute(
                    select(func.coalesce(func.max(ShiftPlanRevision.revision_number), 0)).where(
                        ShiftPlanRevision.company_id == company_id,
                        ShiftPlanRevision.plan_id == pid,
                    )
                )
            ).scalar() or 0
            self.db.add(
                ShiftPlanRevision(
                    id=uuid.uuid4(),
                    company_id=company_id,
                    plan_id=pid,
                    revision_number=int(max_rev) + 1,
                    action="SHIFT_SWAP_APPLIED",
                    actor_id=reviewer_user_id,
                    approval_by=reviewer_user_id,
                    approved_at=now,
                    correlation_id=get_current_correlation_id(),
                    request_id=get_current_request_id(),
                    affected_employee_ids=[str(req_emp.id), str(tgt_emp.id)],
                    reason=note or swap.reason,
                    previous_data={"requester": prev_req, "target": prev_tgt},
                    new_data={"swap_request_id": str(swap.id), "status": "APPROVED"},
                )
            )
            plan.current_revision = max(int(plan.current_revision or 1), int(max_rev) + 1)

        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=reviewer_user_id,
            entity_type="shift_swap_request",
            entity_id=str(swap.id),
            action="SWAP_APPROVED",
            previous_values={"requester": prev_req, "target": prev_tgt},
            new_values={"swap_request_id": str(swap.id), "status": "APPROVED"},
            reason=note or swap.reason,
        )
        recipients = [u for u in (req_emp.user_id, tgt_emp.user_id) if u]
        if recipients:
            await enqueue_roster_notification(
                self.db,
                company_id=company_id,
                event_type="roster.swap.approved",
                dedupe_key=f"swap_approved:{swap.id}",
                recipient_user_ids=recipients,
                title="Shift Swap Approved",
                body=f"Your shift swap ({req_entry.shift_date} <-> {tgt_entry.shift_date}) has been approved and applied.",
                link="/rosters/my",
                category="approvals",
                entity_type="shift_swap_request",
                entity_id=str(swap.id),
                actor_id=reviewer_user_id,
            )

        await self.db.commit()
        await self.db.refresh(swap)
        return swap

    async def reject_swap_request(
        self,
        *,
        swap_id: uuid.UUID,
        company_id: uuid.UUID,
        reviewer_user_id: uuid.UUID,
        reviewer_claims: dict,
        reason: str,
    ) -> ShiftSwapRequest:
        swap = (
            await self.db.execute(
                select(ShiftSwapRequest)
                .where(ShiftSwapRequest.id == swap_id, ShiftSwapRequest.company_id == company_id)
                .with_for_update()
            )
        ).scalars().first()
        if not swap:
            raise AppException(message="Shift swap request not found.", status_code=404)
        if swap.status not in ("PENDING_PEER", "PENDING_APPROVAL"):
            raise AppException(message=f"Swap cannot be rejected in status '{swap.status}'.", status_code=409)
        if not is_org_wide_roster_operator(reviewer_claims):
            await assert_manager_team_scope(self.db, company_id, reviewer_claims, swap.requester_employee_id)

        swap.status = "REJECTED"
        swap.reviewed_by = reviewer_user_id
        swap.reviewed_at = datetime.now(timezone.utc)
        swap.review_note = reason.strip()
        swap.version = int(swap.version or 1) + 1
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=reviewer_user_id,
            entity_type="shift_swap_request",
            entity_id=str(swap.id),
            action="SWAP_REJECTED",
            reason=swap.review_note,
        )
        await self.db.commit()
        await self.db.refresh(swap)
        return swap

    async def withdraw_or_cancel_swap(
        self,
        *,
        swap_id: uuid.UUID,
        company_id: uuid.UUID,
        actor_user_id: uuid.UUID,
        actor_claims: dict,
        reason: Optional[str] = None,
    ) -> ShiftSwapRequest:
        swap = (
            await self.db.execute(
                select(ShiftSwapRequest)
                .where(ShiftSwapRequest.id == swap_id, ShiftSwapRequest.company_id == company_id)
                .with_for_update()
            )
        ).scalars().first()
        if not swap:
            raise AppException(message="Shift swap request not found.", status_code=404)
        if swap.status not in ("PENDING_PEER", "PENDING_APPROVAL"):
            raise AppException(message=f"Swap cannot be withdrawn/cancelled in status '{swap.status}'.", status_code=409)

        req_emp = (
            await self.db.execute(select(Employee).where(Employee.id == swap.requester_employee_id))
        ).scalars().first()
        is_owner = req_emp is not None and req_emp.user_id == actor_user_id
        if not is_owner and not is_org_wide_roster_operator(actor_claims):
            raise AppException(message="Not authorized to withdraw/cancel this shift swap request.", status_code=403)

        swap.status = "WITHDRAWN" if is_owner else "CANCELLED"
        swap.cancelled_by = actor_user_id
        swap.cancelled_at = datetime.now(timezone.utc)
        swap.cancellation_reason = (reason or swap.status).strip()
        swap.version = int(swap.version or 1) + 1
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_user_id,
            entity_type="shift_swap_request",
            entity_id=str(swap.id),
            action=f"SWAP_{swap.status}",
            reason=swap.cancellation_reason,
        )
        await self.db.commit()
        await self.db.refresh(swap)
        return swap


class ShiftRotationService:
    """Automatic shift rotation pattern configuration & deterministic schedule generation (R34)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def create_pattern(
        self,
        *,
        company_id: uuid.UUID,
        created_by: uuid.UUID,
        name: str,
        code: str,
        rotation_type: str,
        cycle_length_days: int,
        sequence: List[Dict[str, Any]],
    ) -> ShiftRotationPattern:
        clean_code = code.strip().upper()[:40]
        dup = (
            await self.db.execute(
                select(ShiftRotationPattern.id).where(
                    ShiftRotationPattern.company_id == company_id,
                    func.upper(ShiftRotationPattern.code) == clean_code,
                )
            )
        ).scalar_one_or_none()
        if dup:
            raise AppException(message=f"Rotation code '{clean_code}' already exists.", status_code=409)
        if not sequence or cycle_length_days < 1:
            raise AppException(message="Rotation pattern requires positive cycle_length_days and non-empty sequence.", status_code=400)

        pattern = ShiftRotationPattern(
            id=uuid.uuid4(),
            company_id=company_id,
            name=name.strip(),
            code=clean_code,
            rotation_type=rotation_type.upper(),
            cycle_length_days=int(cycle_length_days),
            sequence_json=json_safe(sequence),
            created_by=created_by,
        )
        self.db.add(pattern)
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=created_by,
            entity_type="shift_rotation_pattern",
            entity_id=str(pattern.id),
            action="ROTATION_PATTERN_CREATED",
            new_values={"code": clean_code, "rotation_type": pattern.rotation_type, "cycle_length_days": cycle_length_days},
        )
        await self.db.commit()
        await self.db.refresh(pattern)
        return pattern

    async def assign_pattern(
        self,
        *,
        company_id: uuid.UUID,
        pattern_id: uuid.UUID,
        employee_ids: Sequence[uuid.UUID],
        start_date: date,
        end_date: Optional[date],
        offset_days: int,
        actor_id: uuid.UUID,
    ) -> List[ShiftRotationAssignment]:
        pattern = (
            await self.db.execute(
                select(ShiftRotationPattern).where(
                    ShiftRotationPattern.id == pattern_id,
                    ShiftRotationPattern.company_id == company_id,
                    ShiftRotationPattern.is_active == True,  # noqa: E712
                )
            )
        ).scalars().first()
        if not pattern:
            raise AppException(message="Active rotation pattern not found.", status_code=404)

        created: List[ShiftRotationAssignment] = []
        for emp_id in dict.fromkeys(employee_ids):
            emp = (
                await self.db.execute(
                    select(Employee).where(
                        Employee.id == emp_id, Employee.company_id == company_id, Employee.is_deleted == False  # noqa: E712
                    )
                )
            ).scalars().first()
            if not emp:
                raise AppException(message=f"Employee {emp_id} not found.", status_code=404)
            ok, msg = evaluate_employee_eligibility(emp, start_date)
            if not ok:
                raise AppException(message=msg or "Employee ineligible.", status_code=422)

            # Close previous open active rotation assignment cleanly before start_date
            open_prev = (
                await self.db.execute(
                    select(ShiftRotationAssignment).where(
                        ShiftRotationAssignment.company_id == company_id,
                        ShiftRotationAssignment.employee_id == emp_id,
                        ShiftRotationAssignment.end_date.is_(None),
                        ShiftRotationAssignment.is_active == True,  # noqa: E712
                    )
                )
            ).scalars().first()
            if open_prev:
                if open_prev.start_date >= start_date:
                    open_prev.is_active = False
                    open_prev.end_date = open_prev.start_date
                else:
                    open_prev.end_date = start_date - timedelta(days=1)

            row = ShiftRotationAssignment(
                id=uuid.uuid4(),
                company_id=company_id,
                pattern_id=pattern.id,
                employee_id=emp_id,
                start_date=start_date,
                end_date=end_date,
                offset_days=max(0, int(offset_days)),
                is_active=True,
                created_by=actor_id,
            )
            self.db.add(row)
            created.append(row)

        await self.db.commit()
        return created

    async def generate_for_period(
        self,
        *,
        company_id: uuid.UUID,
        actor_id: uuid.UUID,
        start_date: date,
        end_date: date,
        plan_id: Optional[uuid.UUID] = None,
        employee_ids: Optional[Sequence[uuid.UUID]] = None,
    ) -> Dict[str, Any]:
        """Idempotently generate shift plan entries from active ShiftRotationAssignment mappings."""
        if end_date < start_date:
            raise AppException(message="end_date must be >= start_date.", status_code=400)

        conds = [
            ShiftRotationAssignment.company_id == company_id,
            ShiftRotationAssignment.is_active == True,  # noqa: E712
            ShiftRotationAssignment.start_date <= end_date,
            or_(ShiftRotationAssignment.end_date.is_(None), ShiftRotationAssignment.end_date >= start_date),
        ]
        if employee_ids:
            conds.append(ShiftRotationAssignment.employee_id.in_(list(employee_ids)))

        assigns = (
            await self.db.execute(
                select(ShiftRotationAssignment, ShiftRotationPattern)
                .join(ShiftRotationPattern, ShiftRotationAssignment.pattern_id == ShiftRotationPattern.id)
                .where(and_(*conds), ShiftRotationPattern.is_active == True)  # noqa: E712
            )
        ).all()
        if not assigns:
            return {"plan_id": str(plan_id) if plan_id else None, "created": 0, "skipped": 0}

        if plan_id is not None:
            plan = (
                await self.db.execute(
                    select(ShiftPlan).where(ShiftPlan.id == plan_id, ShiftPlan.company_id == company_id).with_for_update()
                )
            ).scalars().first()
            if not plan:
                raise AppException(message="Target roster plan not found.", status_code=404)
            if plan.status in (ShiftPlanStatus.LOCKED, ShiftPlanStatus.ARCHIVED):
                raise AppException(message="Target roster plan is locked/archived.", status_code=409)
        else:
            plan = ShiftPlan(
                id=uuid.uuid4(),
                company_id=company_id,
                plan_type="ROTATION",
                period_start=start_date,
                period_end=end_date,
                status=ShiftPlanStatus.DRAFT,
                source=ShiftPlanSource.MANUAL,
                created_by=actor_id,
            )
            self.db.add(plan)
            await self.db.flush()

        emp_map = {
            e.id: e
            for e in (
                await self.db.execute(
                    select(Employee).where(
                        Employee.company_id == company_id,
                        Employee.id.in_([a.employee_id for a, _ in assigns]),
                        Employee.is_deleted == False,  # noqa: E712
                    )
                )
            )
            .scalars()
            .all()
        }
        exit_map = await load_active_exit_map(self.db, company_id, list(emp_map.keys()))
        shifts_by_id = {
            s.id: s
            for s in (
                await self.db.execute(
                    select(Shift).where(Shift.company_id == company_id, Shift.deleted_at.is_(None), Shift.is_active == True)  # noqa: E712
                )
            )
            .scalars()
            .all()
        }
        leave_rows = (
            await self.db.execute(
                select(LeaveRequest.employee_id, LeaveRequest.start_date, LeaveRequest.end_date)
                .where(
                    LeaveRequest.employee_id.in_(list(emp_map.keys())),
                    func.upper(LeaveRequest.status) == "APPROVED",
                    LeaveRequest.start_date <= end_date,
                    LeaveRequest.end_date >= start_date,
                )
            )
        ).all()
        leave_dates: set[Tuple[uuid.UUID, date]] = set()
        for eid, ls, le in leave_rows:
            cur = max(ls, start_date)
            while cur <= min(le, end_date):
                leave_dates.add((eid, cur))
                cur += timedelta(days=1)

        existing_keys = set(
            (
                await self.db.execute(
                    select(ShiftPlanEntry.employee_id, ShiftPlanEntry.shift_date).where(
                        ShiftPlanEntry.company_id == company_id,
                        ShiftPlanEntry.plan_id == plan.id,
                    )
                )
            ).all()
        )
        comp_tz = await get_company_tz(self.db, str(company_id))
        created = 0
        skipped = 0

        for assign, pattern in assigns:
            emp = emp_map.get(assign.employee_id)
            if not emp:
                continue
            tz = await get_employee_tz(self.db, emp, fallback_company_tz=comp_tz)
            seq = pattern.sequence_json or []
            cycle_len = max(1, int(pattern.cycle_length_days or len(seq)))
            s_cur = max(start_date, assign.start_date)
            s_fin = min(end_date, assign.end_date) if assign.end_date else end_date
            while s_cur <= s_fin:
                if (emp.id, s_cur) in existing_keys or (emp.id, s_cur) in leave_dates:
                    skipped += 1
                    s_cur += timedelta(days=1)
                    continue
                ok, _ = evaluate_employee_eligibility(emp, s_cur, exit_record=exit_map.get(emp.id))
                if not ok:
                    skipped += 1
                    s_cur += timedelta(days=1)
                    continue
                idx = ((s_cur - assign.start_date).days + int(assign.offset_days or 0)) % cycle_len
                slot = seq[idx % len(seq)] if seq else {}
                slot_type_raw = str(slot.get("shift_type") or "DAY").upper()
                try:
                    st_enum = ShiftType(slot_type_raw)
                except ValueError:
                    st_enum = ShiftType.DAY

                sh_id = None
                if slot.get("shift_id"):
                    try:
                        parsed_sid = uuid.UUID(str(slot["shift_id"]))
                        if parsed_sid in shifts_by_id:
                            sh_id = parsed_sid
                    except ValueError:
                        pass

                sh_obj = shifts_by_id.get(sh_id) if sh_id else None
                start_t = sh_obj.start_time if sh_obj else None
                end_t = sh_obj.end_time if sh_obj else None
                break_m = sh_obj.break_duration_minutes if sh_obj else 0
                eff_s_u = eff_e_u = gross_m = net_m = is_on = None
                if start_t and end_t and st_enum not in _OFF_SHIFT_TYPES:
                    eff_s_u, eff_e_u, gross_m, is_on = RosterComplianceEngine.compute_interval_utc(
                        s_cur, start_t, end_t, tz
                    )
                    net_m = max(0, gross_m - int(break_m or 0))

                self.db.add(
                    ShiftPlanEntry(
                        id=uuid.uuid4(),
                        plan_id=plan.id,
                        company_id=company_id,
                        employee_id=emp.id,
                        shift_date=s_cur,
                        split_index=1,
                        shift_type=st_enum,
                        shift_id=sh_id,
                        shift_code=sh_obj.code if sh_obj else None,
                        shift_name=sh_obj.name if sh_obj else st_enum.value,
                        start_time=start_t,
                        end_time=end_t,
                        is_overnight=is_on,
                        break_duration_minutes=break_m,
                        scheduled_gross_minutes=gross_m,
                        scheduled_net_minutes=net_m,
                        night_premium_percent=sh_obj.night_premium_percent if sh_obj else None,
                        effective_start_utc=eff_s_u,
                        effective_end_utc=eff_e_u,
                        approval_status=EntryApprovalStatus.PENDING,
                        is_published_active=False,
                        is_weekly_off=(st_enum in (ShiftType.OFF, ShiftType.WEEKLY_OFF)),
                        source="ROTATION",
                        rotation_pattern_id=pattern.id,
                        created_by=actor_id,
                    )
                )
                existing_keys.add((emp.id, s_cur))
                created += 1
                s_cur += timedelta(days=1)

        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_id,
            entity_type="shift_plan",
            entity_id=str(plan.id),
            action="ROTATION_GENERATED",
            new_values={"created": created, "skipped": skipped, "start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
        )
        await self.db.commit()
        return {"plan_id": str(plan.id), "created": created, "skipped": skipped}


class RosterTemplateService:
    """Reusable versioned recurring roster templates with exception & holiday/leave handling (R35)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def create_template(
        self,
        *,
        company_id: uuid.UUID,
        created_by: uuid.UUID,
        name: str,
        code: str,
        recurrence_type: str,
        effective_from: date,
        effective_to: Optional[date],
        pattern: Dict[str, Any],
        department: Optional[str] = None,
        branch_id: Optional[uuid.UUID] = None,
        exceptions: Optional[List[Dict[str, Any]]] = None,
        respect_holidays: bool = True,
        respect_weekly_offs: bool = True,
    ) -> Tuple[RosterTemplate, RosterTemplateVersion]:
        clean_code = code.strip().upper()[:40]
        dup = (
            await self.db.execute(
                select(RosterTemplate.id).where(
                    RosterTemplate.company_id == company_id, func.upper(RosterTemplate.code) == clean_code
                )
            )
        ).scalar_one_or_none()
        if dup:
            raise AppException(message=f"Template code '{clean_code}' already exists.", status_code=409)

        tpl = RosterTemplate(
            id=uuid.uuid4(),
            company_id=company_id,
            name=name.strip(),
            code=clean_code,
            department=department,
            branch_id=branch_id,
            recurrence_type=recurrence_type.upper(),
            effective_from=effective_from,
            effective_to=effective_to,
            version=1,
            is_active=True,
            created_by=created_by,
        )
        self.db.add(tpl)
        await self.db.flush()

        ver = RosterTemplateVersion(
            id=uuid.uuid4(),
            company_id=company_id,
            template_id=tpl.id,
            version_number=1,
            effective_from=effective_from,
            effective_to=effective_to,
            pattern_json=json_safe(pattern),
            exceptions_json=json_safe(exceptions) if exceptions else None,
            respect_holidays=respect_holidays,
            respect_weekly_offs=respect_weekly_offs,
            created_by=created_by,
        )
        self.db.add(ver)
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=created_by,
            entity_type="roster_template",
            entity_id=str(tpl.id),
            action="TEMPLATE_CREATED",
            new_values={"code": clean_code, "recurrence_type": tpl.recurrence_type, "version": 1},
        )
        await self.db.commit()
        await self.db.refresh(tpl)
        await self.db.refresh(ver)
        return tpl, ver

    async def generate_from_template(
        self,
        *,
        company_id: uuid.UUID,
        template_id: uuid.UUID,
        start_date: date,
        end_date: date,
        employee_ids: Sequence[uuid.UUID],
        actor_id: uuid.UUID,
        plan_id: Optional[uuid.UUID] = None,
    ) -> Dict[str, Any]:
        """Generate entries from active RosterTemplateVersion respecting holidays/weekly-offs/leaves/locks."""
        if end_date < start_date:
            raise AppException(message="end_date must be >= start_date.", status_code=400)

        tpl = (
            await self.db.execute(
                select(RosterTemplate).where(
                    RosterTemplate.id == template_id,
                    RosterTemplate.company_id == company_id,
                    RosterTemplate.is_active == True,  # noqa: E712
                )
            )
        ).scalars().first()
        if not tpl:
            raise AppException(message="Active roster template not found.", status_code=404)

        ver = (
            await self.db.execute(
                select(RosterTemplateVersion)
                .where(
                    RosterTemplateVersion.template_id == tpl.id,
                    RosterTemplateVersion.company_id == company_id,
                    RosterTemplateVersion.effective_from <= end_date,
                    or_(RosterTemplateVersion.effective_to.is_(None), RosterTemplateVersion.effective_to >= start_date),
                )
                .order_by(RosterTemplateVersion.version_number.desc())
            )
        ).scalars().first()
        if not ver:
            raise AppException(message="No effective template version covers this period.", status_code=404)

        if plan_id is not None:
            plan = (
                await self.db.execute(
                    select(ShiftPlan).where(ShiftPlan.id == plan_id, ShiftPlan.company_id == company_id).with_for_update()
                )
            ).scalars().first()
            if not plan:
                raise AppException(message="Target roster plan not found.", status_code=404)
            if plan.status in (ShiftPlanStatus.LOCKED, ShiftPlanStatus.ARCHIVED):
                raise AppException(message="Target roster plan is locked or archived.", status_code=409)
        else:
            plan = ShiftPlan(
                id=uuid.uuid4(),
                company_id=company_id,
                department=tpl.department,
                branch_id=tpl.branch_id,
                plan_type="RECURRING_TEMPLATE",
                period_start=start_date,
                period_end=end_date,
                status=ShiftPlanStatus.DRAFT,
                source=ShiftPlanSource.MANUAL,
                template_id=tpl.id,
                created_by=actor_id,
            )
            self.db.add(plan)
            await self.db.flush()

        emps = list(
            (
                await self.db.execute(
                    select(Employee).where(
                        Employee.company_id == company_id,
                        Employee.id.in_(list(dict.fromkeys(employee_ids))),
                        Employee.is_deleted == False,  # noqa: E712
                    )
                )
            )
            .scalars()
            .all()
        )
        if not emps:
            return {"plan_id": str(plan.id), "created": 0, "skipped": 0}

        emp_ids = [e.id for e in emps]
        exit_map = await load_active_exit_map(self.db, company_id, emp_ids)
        weekly_off_map: Dict[uuid.UUID, List[EmployeeWeeklyOffSchedule]] = {}
        for ws in (
            await self.db.execute(
                select(EmployeeWeeklyOffSchedule).where(
                    EmployeeWeeklyOffSchedule.company_id == company_id,
                    EmployeeWeeklyOffSchedule.employee_id.in_(emp_ids),
                    EmployeeWeeklyOffSchedule.is_active == True,  # noqa: E712
                )
            )
        ).scalars().all():
            weekly_off_map.setdefault(ws.employee_id, []).append(ws)

        policy_map = await preload_roster_policies(self.db, company_id)
        shifts_by_id = {
            s.id: s
            for s in (
                await self.db.execute(
                    select(Shift).where(Shift.company_id == company_id, Shift.deleted_at.is_(None), Shift.is_active == True)  # noqa: E712
                )
            )
            .scalars()
            .all()
        }
        all_holidays = list(
            (
                await self.db.execute(
                    select(HolidayCalendar).where(
                        HolidayCalendar.company_id == company_id,
                        HolidayCalendar.is_archived == False,  # noqa: E712
                        HolidayCalendar.is_optional == False,  # noqa: E712
                    )
                )
            )
            .scalars()
            .all()
        )
        leave_rows = (
            await self.db.execute(
                select(LeaveRequest.employee_id, LeaveRequest.start_date, LeaveRequest.end_date).where(
                    LeaveRequest.employee_id.in_(emp_ids),
                    func.upper(LeaveRequest.status) == "APPROVED",
                    LeaveRequest.start_date <= end_date,
                    LeaveRequest.end_date >= start_date,
                )
            )
        ).all()
        leave_dates: set[Tuple[uuid.UUID, date]] = set()
        for eid, ls, le in leave_rows:
            c = max(ls, start_date)
            while c <= min(le, end_date):
                leave_dates.add((eid, c))
                c += timedelta(days=1)

        existing_keys = set(
            (
                await self.db.execute(
                    select(ShiftPlanEntry.employee_id, ShiftPlanEntry.shift_date).where(
                        ShiftPlanEntry.company_id == company_id, ShiftPlanEntry.plan_id == plan.id
                    )
                )
            ).all()
        )
        exc_by_date: Dict[date, Dict[str, Any]] = {}
        for ex in ver.exceptions_json or []:
            if isinstance(ex, dict) and ex.get("date"):
                try:
                    exc_by_date[date.fromisoformat(str(ex["date"]))] = ex
                except ValueError:
                    pass

        comp_tz = await get_company_tz(self.db, str(company_id))
        pattern = ver.pattern_json or {}
        days_cfg = pattern.get("days") if isinstance(pattern.get("days"), dict) else pattern
        created = 0
        skipped = 0

        for emp in emps:
            tz = await get_employee_tz(self.db, emp, fallback_company_tz=comp_tz)
            pol = select_policy_for_employee(policy_map, company_id, branch_id=emp.branch_id, department_id=emp.department_id)
            emp_hols: set[date] = set()
            if ver.respect_holidays:
                for h in all_holidays:
                    if not _is_holiday_applicable_to_employee(h, emp):
                        continue
                    if start_date <= h.holiday_date <= end_date:
                        emp_hols.add(h.holiday_date)
                    if h.is_recurring:
                        for yr in range(start_date.year, end_date.year + 1):
                            if yr >= h.holiday_date.year:
                                emp_hols.add(project_holiday_date(h.holiday_date, yr))

            cur = start_date
            while cur <= end_date:
                if (emp.id, cur) in existing_keys or (emp.id, cur) in leave_dates:
                    skipped += 1
                    cur += timedelta(days=1)
                    continue
                ok, _ = evaluate_employee_eligibility(emp, cur, policy=pol, exit_record=exit_map.get(emp.id))
                if not ok:
                    skipped += 1
                    cur += timedelta(days=1)
                    continue

                if cur in emp_hols:
                    skipped += 1
                    cur += timedelta(days=1)
                    continue

                if ver.respect_weekly_offs:
                    is_wo = False
                    for ws in weekly_off_map.get(emp.id, []):
                        if ws.effective_from <= cur and (ws.effective_to is None or ws.effective_to >= cur):
                            is_wo = evaluate_weekly_off_schedule(ws, cur)
                            break
                    else:
                        if pol.default_weekly_off_days is not None and cur.weekday() in pol.default_weekly_off_days:
                            is_wo = True
                    if is_wo:
                        skipped += 1
                        cur += timedelta(days=1)
                        continue

                slot = exc_by_date.get(cur) or days_cfg.get(str(cur.weekday())) or days_cfg.get(cur.strftime("%a").upper())
                if not isinstance(slot, dict) or slot.get("skip"):
                    skipped += 1
                    cur += timedelta(days=1)
                    continue

                try:
                    st_enum = ShiftType(str(slot.get("shift_type") or "DAY").upper())
                except ValueError:
                    st_enum = ShiftType.DAY

                sh_obj = None
                if slot.get("shift_id"):
                    try:
                        sh_obj = shifts_by_id.get(uuid.UUID(str(slot["shift_id"])))
                    except ValueError:
                        sh_obj = None

                start_t = sh_obj.start_time if sh_obj else None
                end_t = sh_obj.end_time if sh_obj else None
                break_m = sh_obj.break_duration_minutes if sh_obj else 0
                eff_s_u = eff_e_u = gross_m = net_m = is_on = None
                if start_t and end_t and st_enum not in _OFF_SHIFT_TYPES:
                    eff_s_u, eff_e_u, gross_m, is_on = RosterComplianceEngine.compute_interval_utc(cur, start_t, end_t, tz)
                    net_m = max(0, gross_m - int(break_m or 0))

                self.db.add(
                    ShiftPlanEntry(
                        id=uuid.uuid4(),
                        plan_id=plan.id,
                        company_id=company_id,
                        employee_id=emp.id,
                        shift_date=cur,
                        split_index=1,
                        shift_type=st_enum,
                        shift_id=sh_obj.id if sh_obj else None,
                        shift_code=sh_obj.code if sh_obj else None,
                        shift_name=sh_obj.name if sh_obj else st_enum.value,
                        start_time=start_t,
                        end_time=end_t,
                        is_overnight=is_on,
                        break_duration_minutes=break_m,
                        scheduled_gross_minutes=gross_m,
                        scheduled_net_minutes=net_m,
                        night_premium_percent=sh_obj.night_premium_percent if sh_obj else None,
                        effective_start_utc=eff_s_u,
                        effective_end_utc=eff_e_u,
                        approval_status=EntryApprovalStatus.PENDING,
                        is_published_active=False,
                        source="TEMPLATE",
                        template_id=tpl.id,
                        created_by=actor_id,
                    )
                )
                existing_keys.add((emp.id, cur))
                created += 1
                cur += timedelta(days=1)

        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_id,
            entity_type="roster_template",
            entity_id=str(tpl.id),
            action="TEMPLATE_GENERATED",
            new_values={"plan_id": str(plan.id), "created": created, "skipped": skipped},
        )
        await self.db.commit()
        return {"plan_id": str(plan.id), "template_id": str(tpl.id), "created": created, "skipped": skipped}


async def cleanup_employee_future_rosters(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    employee_id: uuid.UUID,
    cutoff_date: date,
    actor_id: Optional[uuid.UUID] = None,
    reason: str = "Employee exit or deactivation",
) -> dict[str, int]:
    """Cancel future shift assignments/rosters strictly after cutoff_date while preserving history (R36).

    Never deletes or alters finalized attendance, historical payroll records, or dates <= cutoff_date.
    """
    from sqlalchemy import update as sa_update
    from app.models.shift import (
        EmployeeShiftAssignment,
        ShiftChangeRequest,
        ShiftChangeStatus,
    )
    from app.models.shift_plan import (
        ShiftPlanEntry,
        ShiftPlanRevision,
        ShiftPlanStatus,
        ShiftPlan,
    )

    stats = {
        "terminated_shift_assignments": 0,
        "terminated_rotations": 0,
        "cancelled_roster_entries": 0,
        "cancelled_change_requests": 0,
        "cancelled_swap_requests": 0,
    }

    # 1. Remove purely future EmployeeShiftAssignments (effective_from > cutoff_date),
    # and cap ongoing EmployeeShiftAssignments cleanly at cutoff_date.
    assigns = list(
        (
            await db.execute(
                select(EmployeeShiftAssignment)
                .where(
                    EmployeeShiftAssignment.company_id == company_id,
                    EmployeeShiftAssignment.employee_id == employee_id,
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for asg in assigns:
        if asg.effective_from > cutoff_date:
            if asg.is_active:
                asg.is_active = False
                asg.effective_to = cutoff_date
                stats["terminated_shift_assignments"] += 1
        elif asg.effective_to is None or asg.effective_to > cutoff_date:
            asg.effective_to = cutoff_date
            if asg.is_active and cutoff_date < asg.effective_from:
                asg.is_active = False
            stats["terminated_shift_assignments"] += 1

    # 2. Cap active rotation assignments cleanly at cutoff_date
    rot_res = await db.execute(
        sa_update(ShiftRotationAssignment)
        .where(
            ShiftRotationAssignment.company_id == company_id,
            ShiftRotationAssignment.employee_id == employee_id,
            ShiftRotationAssignment.is_active == True,  # noqa: E712
            or_(
                ShiftRotationAssignment.effective_to.is_(None),
                ShiftRotationAssignment.effective_to > cutoff_date,
            ),
        )
        .values(
            effective_to=cutoff_date,
            is_active=False,
        )
    )
    stats["terminated_rotations"] = int(rot_res.rowcount or 0)

    # 3. Mark future ShiftPlanEntry rows (> cutoff_date) inactive so employee no longer appears
    # in open future rosters, recording immutable ShiftPlanRevision trail (skipping LOCKED plans only for active removal note? Even LOCKED/future entries for exited employees should be marked OFF/INACTIVE via revision without deleting rows)
    future_entries = list(
        (
            await db.execute(
                select(ShiftPlanEntry)
                .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                .where(
                    ShiftPlanEntry.company_id == company_id,
                    ShiftPlanEntry.employee_id == employee_id,
                    ShiftPlanEntry.shift_date > cutoff_date,
                    or_(
                        ShiftPlanEntry.is_published_active == True,  # noqa: E712
                        ShiftPlan.status != ShiftPlanStatus.ARCHIVED,
                    ),
                )
                .with_for_update(of=ShiftPlanEntry)
            )
        )
        .scalars()
        .all()
    )
    if future_entries:
        rev_max = int(
            (
                await db.execute(
                    select(func.coalesce(func.max(ShiftPlanRevision.revision_number), 0)).where(
                        ShiftPlanRevision.plan_id.in_(list({e.plan_id for e in future_entries}))
                    )
                )
            ).scalar()
            or 0
        )
        for fe in future_entries:
            prev_active = bool(fe.is_published_active)
            prev_type = fe.shift_type.value if hasattr(fe.shift_type, "value") else str(fe.shift_type)
            if not prev_active and prev_type == "OFF" and "[EXITED_CLEANUP]" in (fe.notes or ""):
                continue
            fe.is_published_active = False
            fe.notes = (
                f"{fe.notes} | [EXITED_CLEANUP:{reason}]".strip(" |")
                if fe.notes
                else f"[EXITED_CLEANUP:{reason}]"
            )
            rev_max += 1
            db.add(
                ShiftPlanRevision(
                    id=uuid.uuid4(),
                    plan_id=fe.plan_id,
                    entry_id=fe.id,
                    company_id=company_id,
                    revision_number=rev_max,
                    action="EMPLOYEE_EXIT_CLEANUP",
                    changed_by=actor_id,
                    reason=f"{reason} (cutoff {cutoff_date.isoformat()})",
                    previous_value={"is_published_active": prev_active, "shift_type": prev_type},
                    new_value={"is_published_active": False, "shift_type": prev_type},
                )
            )
            stats["cancelled_roster_entries"] += 1

    # 4. Cancel pending future ShiftChangeRequests (> cutoff_date)
    chg_res = await db.execute(
        sa_update(ShiftChangeRequest)
        .where(
            ShiftChangeRequest.company_id == company_id,
            ShiftChangeRequest.employee_id == employee_id,
            ShiftChangeRequest.status == ShiftChangeStatus.PENDING,
            ShiftChangeRequest.effective_from > cutoff_date,
        )
        .values(
            status=ShiftChangeStatus.CANCELLED,
            review_notes=f"Auto-cancelled: {reason}",
        )
    )
    stats["cancelled_change_requests"] = int(chg_res.rowcount or 0)

    # 5. Cancel non-terminal future ShiftSwapRequests (> cutoff_date)
    swap_res = await db.execute(
        sa_update(ShiftSwapRequest)
        .where(
            ShiftSwapRequest.company_id == company_id,
            or_(
                ShiftSwapRequest.requester_employee_id == employee_id,
                ShiftSwapRequest.target_employee_id == employee_id,
            ),
            ShiftSwapRequest.status.in_(
                (
                    SwapRequestStatus.PENDING_PEER,
                    SwapRequestStatus.PENDING_MANAGER,
                )
            ),
            ShiftSwapRequest.swap_date > cutoff_date,
        )
        .values(
            status=SwapRequestStatus.CANCELLED,
            review_notes=f"Auto-cancelled: {reason}",
        )
    )
    stats["cancelled_swap_requests"] = int(swap_res.rowcount or 0)

    record_roster_audit(
        db,
        company_id=company_id,
        actor_id=actor_id,
        entity_type="employee_roster_cleanup",
        entity_id=str(employee_id),
        action="EMPLOYEE_FUTURE_ROSTER_CLEANUP",
        new_values={"cutoff_date": cutoff_date.isoformat(), **stats},
        reason=reason,
    )
    return stats
