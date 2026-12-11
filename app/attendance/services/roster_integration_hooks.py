"""Cross-module roster integration hooks (R15 post-publish leave & R36 exit/deactivation cleanup).

All hooks participate in the caller's database transaction without committing independently
and never mutate historical attendance or finalized/locked payroll periods (R21).
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import and_, delete as sa_delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.services.roster_compliance_service import (
    enqueue_roster_notification,
    get_effective_roster_policy,
    json_safe,
    record_roster_audit,
)
from app.models.employee import Employee
from app.models.payroll import PayrollRun
from app.models.payroll_models import PayrollPeriod
from app.models.roster_domain import (
    EmployeeWeeklyOffSchedule,
    ShiftRotationAssignment,
    ShiftSwapRequest,
)
from app.models.shift import EmployeeShiftAssignment, ShiftChangeRequest
from app.models.shift_plan import ShiftPlan, ShiftPlanEntry, ShiftPlanRevision, ShiftType

logger = logging.getLogger(__name__)

_FINALIZED_RUN_STATUSES = (
    "APPROVED",
    "FINALIZED",
    "LOCKED",
    "PAYMENT_PENDING",
    "PARTIALLY_PAID",
    "PAID",
)
_LOCKED_PERIOD_STATUSES = ("LOCKED", "CLOSED")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _entry_snapshot(entry: ShiftPlanEntry) -> dict[str, Any]:
    return json_safe(
        {
            "id": str(entry.id),
            "plan_id": str(entry.plan_id),
            "employee_id": str(entry.employee_id),
            "shift_date": entry.shift_date.isoformat() if entry.shift_date else None,
            "shift_id": str(entry.shift_id) if entry.shift_id else None,
            "shift_version_id": str(entry.shift_version_id) if entry.shift_version_id else None,
            "shift_type": entry.shift_type.value if isinstance(entry.shift_type, ShiftType) else str(entry.shift_type),
            "is_published_active": bool(entry.is_published_active),
            "is_weekly_off": bool(entry.is_weekly_off),
            "is_override": bool(entry.is_override),
            "override_reason": entry.override_reason,
            "cancelled_at": entry.cancelled_at.isoformat() if entry.cancelled_at else None,
            "notes": entry.notes,
        }
    )


async def _load_locked_payroll_markers(
    db: AsyncSession,
    company_id: uuid.UUID,
) -> tuple[list[tuple[date, date]], set[tuple[int, int]]]:
    """Return locked period date ranges and finalized (year, month) run markers for tenant."""
    locked_ranges: list[tuple[date, date]] = []
    locked_year_months: set[tuple[int, int]] = set()

    period_stmt = select(PayrollPeriod).where(
        PayrollPeriod.company_id == company_id,
        or_(
            PayrollPeriod.is_locked.is_(True),
            PayrollPeriod.status.in_(_LOCKED_PERIOD_STATUSES),
        ),
    )
    for period in (await db.execute(period_stmt)).scalars().all():
        if period.start_date and period.end_date:
            locked_ranges.append((period.start_date, period.end_date))
        if period.period_year and period.period_month:
            locked_year_months.add((int(period.period_year), int(period.period_month)))

    run_stmt = select(PayrollRun.period_year, PayrollRun.period_month).where(
        PayrollRun.company_id == company_id,
        PayrollRun.status.in_(_FINALIZED_RUN_STATUSES),
    )
    for yr, mo in (await db.execute(run_stmt)).all():
        if yr and mo:
            locked_year_months.add((int(yr), int(mo)))

    return locked_ranges, locked_year_months


def _is_date_payroll_locked(
    target_date: date,
    locked_ranges: list[tuple[date, date]],
    locked_year_months: set[tuple[int, int]],
) -> bool:
    for p_start, p_end in locked_ranges:
        if p_start <= target_date <= p_end:
            return True
    return (target_date.year, target_date.month) in locked_year_months


async def _next_plan_revision_counters(
    db: AsyncSession,
    company_id: uuid.UUID,
    plan_ids: Iterable[uuid.UUID],
) -> dict[uuid.UUID, int]:
    pids = list(set(plan_ids))
    if not pids:
        return {}
    stmt = (
        select(
            ShiftPlanRevision.plan_id,
            func.coalesce(func.max(ShiftPlanRevision.revision_number), 0),
        )
        .where(
            ShiftPlanRevision.company_id == company_id,
            ShiftPlanRevision.plan_id.in_(pids),
        )
        .group_by(ShiftPlanRevision.plan_id)
    )
    counters: dict[uuid.UUID, int] = {pid: 0 for pid in pids}
    for pid, max_rev in (await db.execute(stmt)).all():
        if pid is not None:
            counters[pid] = int(max_rev or 0)
    return counters


async def _resolve_employee_and_manager_user_ids(
    db: AsyncSession,
    company_id: uuid.UUID,
    employee: Employee,
) -> list[uuid.UUID]:
    recipient_ids: list[uuid.UUID] = []
    if getattr(employee, "user_id", None):
        recipient_ids.append(employee.user_id)
    mgr_emp_ids = [
        mid
        for mid in (
            getattr(employee, "reporting_manager_id", None),
            getattr(employee, "manager_id", None),
        )
        if mid is not None
    ]
    if mgr_emp_ids:
        mgr_stmt = select(Employee.user_id).where(
            Employee.company_id == company_id,
            Employee.id.in_(mgr_emp_ids),
            Employee.user_id.is_not(None),
        )
        for uid in (await db.execute(mgr_stmt)).scalars().all():
            if uid and uid not in recipient_ids:
                recipient_ids.append(uid)
    return recipient_ids


async def reconcile_post_publish_leave(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    employee_id: uuid.UUID,
    start_date: date,
    end_date: date,
    leave_request_id: uuid.UUID,
    leave_type: str,
    duration_type: str = "FULL_DAY",
    half_day_dates: Optional[Sequence[Any]] = None,
    actor_user_id: Optional[uuid.UUID] = None,
) -> dict[str, Any]:
    """Reconcile existing published/planned roster entries when leave is approved (R15)."""
    employee = (
        await db.execute(
            select(Employee)
            .where(
                Employee.id == employee_id,
                Employee.company_id == company_id,
                Employee.is_deleted.is_(False),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if employee is None:
        return {"affected_entries": 0, "skipped_finalized": 0}

    policy = await get_effective_roster_policy(
        db,
        company_id,
        branch_id=getattr(employee, "branch_id", None),
        department_id=getattr(employee, "department_id", None),
    )

    entries_stmt = (
        select(ShiftPlanEntry)
        .where(
            ShiftPlanEntry.company_id == company_id,
            ShiftPlanEntry.employee_id == employee_id,
            ShiftPlanEntry.shift_date >= start_date,
            ShiftPlanEntry.shift_date <= end_date,
            ShiftPlanEntry.cancelled_at.is_(None),
        )
        .order_by(ShiftPlanEntry.shift_date.asc(), ShiftPlanEntry.split_index.asc())
        .with_for_update()
    )
    entries = list((await db.execute(entries_stmt)).scalars().all())
    if not entries:
        return {"affected_entries": 0, "skipped_finalized": 0}

    plan_ids = list({e.plan_id for e in entries})
    plans = list(
        (
            await db.execute(
                select(ShiftPlan)
                .where(ShiftPlan.company_id == company_id, ShiftPlan.id.in_(plan_ids))
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    plan_map = {p.id: p for p in plans}
    rev_counters = await _next_plan_revision_counters(db, company_id, plan_ids)
    locked_ranges, locked_yms = await _load_locked_payroll_markers(db, company_id)

    half_day_set: set[date] = set()
    for raw_d in half_day_dates or []:
        if isinstance(raw_d, date):
            half_day_set.add(raw_d)
        elif isinstance(raw_d, str):
            try:
                half_day_set.add(date.fromisoformat(raw_d[:10]))
            except ValueError:
                pass
    norm_dur = str(duration_type or "FULL_DAY").upper()

    action_mode = str(policy.post_publish_leave_action or "MARK_ON_LEAVE").upper()
    affected = 0
    skipped_finalized = 0
    now = _now_utc()

    for entry in entries:
        if _is_date_payroll_locked(entry.shift_date, locked_ranges, locked_yms):
            skipped_finalized += 1
            record_roster_audit(
                db,
                company_id=company_id,
                actor_id=actor_user_id,
                employee_id=employee_id,
                entity_type="shift_plan_entry",
                entity_id=str(entry.id),
                action="POST_PUBLISH_LEAVE_PAYROLL_LOCKED_SKIP",
                previous_values=_entry_snapshot(entry),
                new_values={"leave_request_id": str(leave_request_id), "leave_type": leave_type},
                reason=f"Preserved finalized payroll roster entry for {entry.shift_date.isoformat()}",
            )
            continue

        prev_snap = _entry_snapshot(entry)
        is_half_or_partial = (
            entry.shift_date in half_day_set
            or norm_dur in ("HALF_DAY", "FIRST_HALF", "SECOND_HALF", "PARTIAL_DAY", "HOURLY")
        )

        leave_note = f"Approved {leave_type} leave ({norm_dur}, req={leave_request_id})"
        if is_half_or_partial:
            entry.is_override = True
            entry.override_reason = f"PARTIAL_LEAVE:{leave_type}:{norm_dur}:{leave_request_id}"
            entry.notes = f"{entry.notes} | {leave_note}".strip(" |") if entry.notes else leave_note
            rev_action = "POST_PUBLISH_HALF_DAY_LEAVE_MARKED"
        elif action_mode == "REVOKE_ROSTER_ENTRY":
            entry.cancelled_at = now
            entry.cancelled_by = actor_user_id
            entry.cancellation_reason = leave_note
            entry.is_published_active = False
            rev_action = "POST_PUBLISH_LEAVE_REVOKED"
        elif action_mode == "FLAG_CONFLICT":
            entry.is_override = True
            entry.override_reason = f"LEAVE_CONFLICT:{leave_type}:{leave_request_id}"
            entry.notes = f"{entry.notes} | CONFLICT: {leave_note}".strip(" |") if entry.notes else f"CONFLICT: {leave_note}"
            rev_action = "POST_PUBLISH_LEAVE_CONFLICT_FLAGGED"
        else:
            entry.shift_type = ShiftType.LEAVE
            entry.is_published_active = False
            entry.is_override = True
            entry.override_reason = f"ON_LEAVE:{leave_type}:{leave_request_id}"
            entry.notes = f"{entry.notes} | {leave_note}".strip(" |") if entry.notes else leave_note
            rev_action = "POST_PUBLISH_LEAVE_MARKED"

        entry.version = int(entry.version or 1) + 1
        entry.updated_by = actor_user_id
        affected += 1

        next_rev = rev_counters.get(entry.plan_id, 0) + 1
        rev_counters[entry.plan_id] = next_rev
        if entry.plan_id in plan_map:
            plan_map[entry.plan_id].current_revision = next_rev

        db.add(
            ShiftPlanRevision(
                company_id=company_id,
                plan_id=entry.plan_id,
                entry_id=entry.id,
                employee_id=employee_id,
                affected_employee_ids=[str(employee_id)],
                revision_number=next_rev,
                action=rev_action,
                actor_id=actor_user_id,
                approval_by=actor_user_id,
                approved_at=now,
                reason=leave_note,
                previous_data=prev_snap,
                new_data=_entry_snapshot(entry),
            )
        )
        record_roster_audit(
            db,
            company_id=company_id,
            actor_id=actor_user_id,
            employee_id=employee_id,
            entity_type="shift_plan_entry",
            entity_id=str(entry.id),
            action=rev_action,
            previous_values=prev_snap,
            new_values=_entry_snapshot(entry),
            reason=leave_note,
        )

    if affected > 0:
        recipients = await _resolve_employee_and_manager_user_ids(db, company_id, employee)
        if recipients:
            await enqueue_roster_notification(
                db,
                company_id=company_id,
                event_type="POST_PUBLISH_LEAVE_RECONCILED",
                dedupe_key=f"leave-reconcile:{company_id}:{leave_request_id}",
                recipient_user_ids=recipients,
                title="Roster updated for approved leave",
                body=(
                    f"{affected} roster entry(s) between {start_date.isoformat()} and "
                    f"{end_date.isoformat()} updated after {leave_type} leave approval."
                ),
                entity_type="leave_request",
                entity_id=str(leave_request_id),
                actor_id=actor_user_id,
                metadata={
                    "employee_id": str(employee_id),
                    "affected_entries": affected,
                    "action_mode": action_mode,
                },
            )

    return {"affected_entries": affected, "skipped_finalized": skipped_finalized}


async def cleanup_employee_future_rosters(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    employee_id: uuid.UUID,
    cutoff_date: date,
    reason: str,
    actor_user_id: Optional[uuid.UUID] = None,
) -> dict[str, int]:
    """Cancel/close future roster assignments strictly after `cutoff_date` on exit/deactivation (R36).

    Never deletes historical attendance, historical assignments <= cutoff_date, or finalized payroll entries.
    """
    now = _now_utc()
    employee = (
        await db.execute(
            select(Employee).where(
                Employee.id == employee_id,
                Employee.company_id == company_id,
            )
        )
    ).scalar_one_or_none()

    locked_ranges, locked_yms = await _load_locked_payroll_markers(db, company_id)

    # 1. Cancel future ShiftPlanEntry rows strictly after cutoff_date
    entry_stmt = (
        select(ShiftPlanEntry)
        .where(
            ShiftPlanEntry.company_id == company_id,
            ShiftPlanEntry.employee_id == employee_id,
            ShiftPlanEntry.shift_date > cutoff_date,
            ShiftPlanEntry.cancelled_at.is_(None),
        )
        .with_for_update()
    )
    future_entries = list((await db.execute(entry_stmt)).scalars().all())
    plan_ids = list({e.plan_id for e in future_entries})
    plan_map: dict[uuid.UUID, ShiftPlan] = {}
    if plan_ids:
        plans = list(
            (
                await db.execute(
                    select(ShiftPlan)
                    .where(ShiftPlan.company_id == company_id, ShiftPlan.id.in_(plan_ids))
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        plan_map = {p.id: p for p in plans}
    rev_counters = await _next_plan_revision_counters(db, company_id, plan_ids)

    cancelled_entries = 0
    for entry in future_entries:
        if _is_date_payroll_locked(entry.shift_date, locked_ranges, locked_yms):
            continue
        prev_snap = _entry_snapshot(entry)
        entry.cancelled_at = now
        entry.cancelled_by = actor_user_id
        entry.cancellation_reason = reason
        entry.is_published_active = False
        entry.version = int(entry.version or 1) + 1
        entry.updated_by = actor_user_id
        cancelled_entries += 1

        next_rev = rev_counters.get(entry.plan_id, 0) + 1
        rev_counters[entry.plan_id] = next_rev
        if entry.plan_id in plan_map:
            plan_map[entry.plan_id].current_revision = next_rev

        db.add(
            ShiftPlanRevision(
                company_id=company_id,
                plan_id=entry.plan_id,
                entry_id=entry.id,
                employee_id=employee_id,
                affected_employee_ids=[str(employee_id)],
                revision_number=next_rev,
                action="EMPLOYEE_EXIT_FUTURE_ENTRY_CANCELLED",
                actor_id=actor_user_id,
                reason=reason,
                previous_data=prev_snap,
                new_data=_entry_snapshot(entry),
            )
        )

    # 2. Terminate/close active & future EmployeeShiftAssignment rows
    assign_stmt = (
        select(EmployeeShiftAssignment)
        .where(
            EmployeeShiftAssignment.company_id == company_id,
            EmployeeShiftAssignment.employee_id == employee_id,
            or_(
                EmployeeShiftAssignment.effective_to.is_(None),
                EmployeeShiftAssignment.effective_to > cutoff_date,
            ),
        )
        .with_for_update()
    )
    assignments = list((await db.execute(assign_stmt)).scalars().all())
    closed_assignments = 0
    removed_future_assignments: list[uuid.UUID] = []
    for asg in assignments:
        if asg.effective_from > cutoff_date:
            removed_future_assignments.append(asg.id)
        else:
            asg.effective_to = cutoff_date
            closed_assignments += 1
    if removed_future_assignments:
        await db.execute(
            sa_delete(EmployeeShiftAssignment).where(
                EmployeeShiftAssignment.company_id == company_id,
                EmployeeShiftAssignment.id.in_(removed_future_assignments),
            )
        )
        closed_assignments += len(removed_future_assignments)

    # 3. Cap weekly-off schedules & rotation assignments at cutoff_date
    woff_stmt = (
        select(EmployeeWeeklyOffSchedule)
        .where(
            EmployeeWeeklyOffSchedule.company_id == company_id,
            EmployeeWeeklyOffSchedule.employee_id == employee_id,
            EmployeeWeeklyOffSchedule.is_active.is_(True),
            or_(
                EmployeeWeeklyOffSchedule.effective_to.is_(None),
                EmployeeWeeklyOffSchedule.effective_to > cutoff_date,
            ),
        )
        .with_for_update()
    )
    for woff in (await db.execute(woff_stmt)).scalars().all():
        if woff.effective_from > cutoff_date:
            woff.is_active = False
        else:
            woff.effective_to = cutoff_date

    rot_stmt = (
        select(ShiftRotationAssignment)
        .where(
            ShiftRotationAssignment.company_id == company_id,
            ShiftRotationAssignment.employee_id == employee_id,
            ShiftRotationAssignment.is_active.is_(True),
            or_(
                ShiftRotationAssignment.end_date.is_(None),
                ShiftRotationAssignment.end_date > cutoff_date,
            ),
        )
        .with_for_update()
    )
    for rot in (await db.execute(rot_stmt)).scalars().all():
        if rot.start_date > cutoff_date:
            rot.is_active = False
        else:
            rot.end_date = cutoff_date

    # 4. Cancel future pending shift change and swap requests
    chg_stmt = (
        select(ShiftChangeRequest)
        .where(
            ShiftChangeRequest.company_id == company_id,
            ShiftChangeRequest.employee_id == employee_id,
            ShiftChangeRequest.status == "PENDING",
            ShiftChangeRequest.effective_date > cutoff_date,
        )
        .with_for_update()
    )
    cancelled_changes = 0
    for chg in (await db.execute(chg_stmt)).scalars().all():
        chg.status = "CANCELLED"
        chg.cancelled_by = actor_user_id
        chg.cancelled_at = now
        chg.cancellation_reason = reason
        cancelled_changes += 1

    swap_stmt = (
        select(ShiftSwapRequest)
        .where(
            ShiftSwapRequest.company_id == company_id,
            ShiftSwapRequest.status.in_(("PENDING_PEER", "PENDING_APPROVAL")),
            or_(
                ShiftSwapRequest.requester_employee_id == employee_id,
                ShiftSwapRequest.target_employee_id == employee_id,
            ),
            or_(
                ShiftSwapRequest.requester_shift_date > cutoff_date,
                ShiftSwapRequest.target_shift_date > cutoff_date,
            ),
        )
        .with_for_update()
    )
    cancelled_swaps = 0
    for sw in (await db.execute(swap_stmt)).scalars().all():
        sw.status = "CANCELLED"
        sw.cancelled_by = actor_user_id
        sw.cancelled_at = now
        sw.cancellation_reason = reason
        cancelled_swaps += 1

    summary = {
        "cancelled_entries": cancelled_entries,
        "closed_assignments": closed_assignments,
        "cancelled_change_requests": cancelled_changes,
        "cancelled_swap_requests": cancelled_swaps,
    }
    record_roster_audit(
        db,
        company_id=company_id,
        actor_id=actor_user_id,
        employee_id=employee_id,
        entity_type="employee_roster_lifecycle",
        entity_id=str(employee_id),
        action="CLEANUP_FUTURE_ROSTERS_ON_EXIT",
        new_values={**summary, "cutoff_date": cutoff_date.isoformat()},
        reason=reason,
    )

    if employee is not None and any(summary.values()):
        recipients = await _resolve_employee_and_manager_user_ids(db, company_id, employee)
        mgr_recipients = [uid for uid in recipients if uid != getattr(employee, "user_id", None)]
        if mgr_recipients:
            await enqueue_roster_notification(
                db,
                company_id=company_id,
                event_type="EMPLOYEE_EXIT_ROSTER_CLEANUP",
                dedupe_key=f"exit-cleanup:{company_id}:{employee_id}:{cutoff_date.isoformat()}",
                recipient_user_ids=mgr_recipients,
                title="Future roster cleaned up on employee exit/deactivation",
                body=(
                    f"Future roster items after {cutoff_date.isoformat()} cleaned up "
                    f"({cancelled_entries} entries, {closed_assignments} assignments)."
                ),
                entity_type="employee",
                entity_id=str(employee_id),
                actor_id=actor_user_id,
                metadata=summary,
            )

    return summary
