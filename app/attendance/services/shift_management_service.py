"""Shift Management Service - CRUD, effective versioning, overlap-safe assignments, and change requests."""

from __future__ import annotations

import logging
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.attendance import Attendance
from app.attendance.services.roster_compliance_service import (
    enqueue_roster_notification,
    evaluate_employee_eligibility,
    get_effective_roster_policy,
    load_active_exit_map,
    record_roster_audit,
)
from app.attendance.services.roster_rbac import (
    assert_manager_team_scope,
    get_authorized_manager_employee_ids,
)
from app.attendance.services.roster_integration_hooks import _load_locked_payroll_markers
from app.attendance.services.validation_service import assert_attendance_period_editable
from app.attendance.utils.time_parse import parse_time_str
from app.attendance.utils.timezone import company_today, get_company_tz
from app.core.cache_layer import invalidate_shifts_cache
from app.core.exceptions import AppException
from app.middleware.request_id import get_current_correlation_id, get_current_request_id
from app.models.audit_log import create_audit_entry
from app.models.employee import Employee
from app.models.payroll_models import PayrollPeriod
from app.models.shift import (
    EmployeeShiftAssignment,
    Shift,
    ShiftAllowancePolicy,
    ShiftChangeRequest,
    ShiftVersion,
)
from app.models.shift_plan import (
    EntryApprovalStatus,
    ShiftPlan,
    ShiftPlanEntry,
    ShiftPlanStatus,
    ShiftType,
)
from app.models.user.role import RoleEnum

logger = logging.getLogger(__name__)

_OFF_SHIFT_TYPE_VALUES = {
    ShiftType.OFF.value,
    ShiftType.WEEKLY_OFF.value,
    ShiftType.HOLIDAY.value,
    ShiftType.LEAVE.value,
}


def _to_time_obj(val: Any) -> time:
    if isinstance(val, time):
        return val
    return parse_time_str(val)


def _end_minutes_on_next_day(start_t: time, end_t: time) -> Optional[int]:
    """If a shift crosses midnight, return minutes past midnight on the next day when it ends."""
    if end_t < start_t:
        return end_t.hour * 60 + end_t.minute
    return None


def _ranges_overlap(a_start: date, a_end: Optional[date], b_start: date, b_end: Optional[date]) -> bool:
    """Inclusive date-interval overlap check supporting open-ended bounds (None = +infinity)."""
    a_ok = a_end is None or a_end >= b_start
    b_ok = b_end is None or b_end >= a_start
    return a_ok and b_ok


def _month_intersects_interval(year: int, month: int, start: date, end: Optional[date]) -> bool:
    first = date(year, month, 1)
    last = date(year + 1, 1, 1) - timedelta(days=1) if month == 12 else date(year, month + 1, 1) - timedelta(days=1)
    return _ranges_overlap(first, last, start, end)


class ShiftManagementService:
    """Service for shift CRUD, effective-dated configuration versions, and conflict-safe assignments."""

    async def _assert_interval_unlocked(
        self, company_id: uuid.UUID, start: date, end: Optional[date]
    ) -> None:
        locked_ranges, locked_months = await _load_locked_payroll_markers(self.db, company_id)
        attendance_conditions = [
            PayrollPeriod.company_id == company_id,
            PayrollPeriod.attendance_locked_at.is_not(None),
            PayrollPeriod.end_date >= start,
        ]
        if end is not None:
            attendance_conditions.append(PayrollPeriod.start_date <= end)
        attendance_locks = (await self.db.execute(
            select(PayrollPeriod.start_date, PayrollPeriod.end_date).where(*attendance_conditions)
        )).all()
        if any(_ranges_overlap(a, b, start, end) for a, b in locked_ranges) or any(
            _month_intersects_interval(year, month, start, end)
            for year, month in locked_months
        ) or bool(attendance_locks):
            raise AppException(
                message="Shift change intersects a finalized attendance or payroll period.",
                status_code=409,
            )

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # ─────────────────────────────────────────────────────────────────────────
    # Shift CRUD & Effective-Dated Configuration Versioning
    # ─────────────────────────────────────────────────────────────────────────

    async def create_shift(
        self,
        company_id: uuid.UUID,
        created_by: Optional[uuid.UUID],
        name: str,
        code: Optional[str],
        start_time: Any,
        end_time: Any,
        grace_period_minutes: int = 15,
        break_duration_minutes: int = 60,
        is_night_shift: bool = False,
        night_premium_percent: float | Decimal = Decimal("0.00"),
        working_days: Optional[List[str]] = None,
        is_active: bool = True,
        is_default: bool = False,
        color: Optional[str] = None,
        description: Optional[str] = None,
        *,
        department: Optional[str] = None,
        department_id: Optional[uuid.UUID] = None,
        branch_id: Optional[uuid.UUID] = None,
        split_shift_allowed: bool = False,
        night_premium_fixed_paise: Optional[int] = None,
    ) -> Shift:
        """Create a new shift and seed its initial ShiftVersion snapshot."""
        clean_name = (name or "").strip()
        if not clean_name:
            raise AppException(message="Shift name is required.", status_code=400)

        start = _to_time_obj(start_time)
        end = _to_time_obj(end_time)
        duration, work_hours, is_overnight = self._validate_timing_bounds(
            start, end, grace_period_minutes, break_duration_minutes
        )

        if is_default and not is_active:
            raise AppException(message="Default shift cannot be inactive.", status_code=400)

        norm_code = await self._resolve_or_validate_code(company_id, clean_name, code)
        await self._check_duplicate_shift(company_id, clean_name, norm_code)

        if is_default:
            await self._unset_current_default(
                company_id,
                department_id=department_id,
                branch_id=branch_id,
            )

        eff_night = bool(is_night_shift)
        eff_premium = (
            Decimal(str(night_premium_percent or "0.00")).quantize(Decimal("0.01"))
            if eff_night
            else Decimal("0.00")
        )
        eff_fixed_paise = int(night_premium_fixed_paise) if (eff_night and night_premium_fixed_paise is not None) else None
        eff_days = list(working_days) if working_days else ["Mon", "Tue", "Wed", "Thu", "Fri"]

        shift = Shift(
            company_id=company_id,
            name=clean_name,
            code=norm_code,
            start_time=start,
            end_time=end,
            is_overnight=is_overnight,
            duration_minutes=duration,
            grace_period_minutes=grace_period_minutes,
            break_duration_minutes=break_duration_minutes,
            work_hours=work_hours,
            is_night_shift=eff_night,
            night_premium_percent=eff_premium,
            night_premium_fixed_paise=eff_fixed_paise,
            split_shift_allowed=bool(split_shift_allowed),
            department=department,
            department_id=department_id,
            branch_id=branch_id,
            working_days=eff_days,
            is_active=is_active,
            is_default=is_default,
            version=1,
            color=color,
            description=description,
            created_by=created_by,
            updated_by=created_by,
        )
        self.db.add(shift)
        try:
            await self.db.flush()
        except IntegrityError as exc:
            await self.db.rollback()
            raise AppException(
                message="Shift violates uniqueness constraint (duplicate name/code or active default shift).",
                status_code=409,
            ) from exc

        initial_version = ShiftVersion(
            shift_id=shift.id,
            company_id=company_id,
            version_number=1,
            effective_from=date(1970, 1, 1),
            effective_to=None,
            code=shift.code,
            name=shift.name,
            start_time=shift.start_time,
            end_time=shift.end_time,
            is_overnight=shift.is_overnight,
            duration_minutes=shift.duration_minutes,
            break_duration_minutes=shift.break_duration_minutes,
            grace_period_minutes=shift.grace_period_minutes,
            work_hours=shift.work_hours,
            is_night_shift=shift.is_night_shift,
            night_premium_percent=shift.night_premium_percent,
            night_premium_fixed_paise=eff_fixed_paise,
            split_shift_allowed=bool(split_shift_allowed),
            working_days=list(shift.working_days),
            is_active=shift.is_active,
            created_by=created_by,
            change_reason="Initial shift configuration",
        )
        self.db.add(initial_version)
        self.db.add(
            create_audit_entry(
                action="SHIFT_CREATED",
                company_id=company_id,
                user_id=created_by,
                entity_type="shift",
                entity_id=str(shift.id),
                details=f"Created shift '{shift.name}' ({shift.code}) {start.strftime('%H:%M')}-{end.strftime('%H:%M')}",
            )
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=created_by,
            entity_type="shift",
            entity_id=str(shift.id),
            action="SHIFT_CREATED",
            new_values={
                "name": shift.name,
                "code": shift.code,
                "night_premium_percent": str(eff_premium),
                "night_premium_fixed_paise": eff_fixed_paise,
                "split_shift_allowed": bool(split_shift_allowed),
            },
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=updated_by,
            entity_type="shift",
            entity_id=str(shift.id),
            action="SHIFT_UPDATED",
            new_values={
                "version": shift.version,
                "effective_from": eff_from.isoformat(),
                "start_time": new_start.strftime("%H:%M"),
                "end_time": new_end.strftime("%H:%M"),
                "night_premium_percent": str(new_premium),
            },
            reason=change_reason,
        )
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise AppException(
                message="Shift violates uniqueness constraint (duplicate name/code or active default shift).",
                status_code=409,
            ) from exc
        await self.db.refresh(shift)
        await self._invalidate_cache_safe(company_id)
        return shift

    async def update_shift(
        self,
        shift_id: uuid.UUID,
        company_id: uuid.UUID,
        *,
        updated_by: Optional[uuid.UUID] = None,
        effective_from: Optional[date] = None,
        change_reason: Optional[str] = None,
        allow_retroactive: bool = False,
        actor_role: Optional[str] = None,
        **updates: Any,
    ) -> Shift:
        """Update shift while preserving historical effective-dated ShiftVersions & payroll integrity."""
        stmt = (
            select(Shift)
            .where(and_(Shift.id == shift_id, Shift.company_id == company_id, Shift.deleted_at.is_(None)))
            .with_for_update()
        )
        shift = (await self.db.execute(stmt)).scalars().first()
        if not shift:
            raise AppException(message="Shift not found.", status_code=404)

        old_name = shift.name
        new_name = (updates.get("name") or shift.name).strip() if updates.get("name") is not None else shift.name
        if not new_name:
            raise AppException(message="Shift name cannot be blank.", status_code=400)

        new_code = updates.get("code")
        if new_code is not None:
            new_code = new_code.strip().upper()
            if not re.match(r"^[A-Z0-9_-]{2,20}$", new_code):
                raise AppException(message="Shift code must match ^[A-Z0-9_-]{2,20}$.", status_code=400)
        else:
            new_code = shift.code

        if new_name.lower() != shift.name.lower() or new_code != shift.code:
            await self._check_duplicate_shift(company_id, new_name, new_code, exclude_id=shift_id)

        new_is_default = updates.get("is_default") if updates.get("is_default") is not None else shift.is_default
        new_is_active = updates.get("is_active") if updates.get("is_active") is not None else shift.is_active
        new_dept_id = updates["department_id"] if "department_id" in updates else getattr(shift, "department_id", None)
        new_branch_id = updates["branch_id"] if "branch_id" in updates else getattr(shift, "branch_id", None)
        new_dept = updates["department"] if "department" in updates else getattr(shift, "department", None)
        if new_is_default and not new_is_active:
            raise AppException(
                message="Cannot deactivate the default shift. Assign another default shift first.",
                status_code=409,
            )

        if updates.get("is_default") is True and not shift.is_default:
            await self._unset_current_default(
                company_id, exclude_id=shift_id, department_id=new_dept_id, branch_id=new_branch_id
            )

        new_start = _to_time_obj(updates["start_time"]) if updates.get("start_time") is not None else _to_time_obj(shift.start_time)
        new_end = _to_time_obj(updates["end_time"]) if updates.get("end_time") is not None else _to_time_obj(shift.end_time)
        new_grace = (
            int(updates["grace_period_minutes"])
            if updates.get("grace_period_minutes") is not None
            else int(shift.grace_period_minutes or 0)
        )
        new_break = (
            int(updates["break_duration_minutes"])
            if updates.get("break_duration_minutes") is not None
            else int(shift.break_duration_minutes or 0)
        )
        new_duration, new_work_hours, new_is_overnight = self._validate_timing_bounds(
            new_start, new_end, new_grace, new_break
        )

        new_is_night = (
            bool(updates["is_night_shift"])
            if updates.get("is_night_shift") is not None
            else bool(shift.is_night_shift)
        )
        old_premium = Decimal(str(shift.night_premium_percent or "0.00")).quantize(Decimal("0.01"))
        if updates.get("is_night_shift") is False:
            new_premium = Decimal("0.00")
        elif updates.get("night_premium_percent") is not None:
            new_premium = (
                Decimal(str(updates["night_premium_percent"])).quantize(Decimal("0.01"))
                if new_is_night
                else Decimal("0.00")
            )
        else:
            new_premium = old_premium if new_is_night else Decimal("0.00")

        new_fixed_paise = (
            int(updates["night_premium_fixed_paise"])
            if updates.get("night_premium_fixed_paise") is not None and new_is_night
            else (getattr(shift, "night_premium_fixed_paise", None) if new_is_night else None)
        )
        new_split_allowed = (
            bool(updates["split_shift_allowed"])
            if updates.get("split_shift_allowed") is not None
            else bool(getattr(shift, "split_shift_allowed", False))
        )

        new_working_days = (
            list(updates["working_days"])
            if updates.get("working_days") is not None
            else list(shift.working_days or ["Mon", "Tue", "Wed", "Thu", "Fri"])
        )

        schedule_fields_changed = (
            new_start != _to_time_obj(shift.start_time)
            or new_end != _to_time_obj(shift.end_time)
            or new_break != int(shift.break_duration_minutes or 0)
            or new_grace != int(shift.grace_period_minutes or 0)
            or new_working_days != list(shift.working_days or [])
            or new_is_night != bool(shift.is_night_shift)
            or new_premium != old_premium
            or new_fixed_paise != getattr(shift, "night_premium_fixed_paise", None)
            or new_split_allowed != bool(getattr(shift, "split_shift_allowed", False))
            or new_name != old_name
        )

        tz = await get_company_tz(self.db, str(company_id))
        today = company_today(tz)
        eff_from = effective_from or today

        if schedule_fields_changed:
            # Never allow retroactive mutation across locked payroll periods
            await assert_attendance_period_editable(
                self.db,
                company_id,
                eff_from,
                action="update shift schedule configuration",
                allow_retroactive=allow_retroactive,
                actor_role=actor_role,
            )
            # If explicitly backdating effective_from into the past, guard existing Attendance logs
            if eff_from < today and not allow_retroactive:
                existing_att_cnt = (
                    await self.db.execute(
                        select(func.count(Attendance.id)).where(
                            Attendance.company_id == company_id,
                            Attendance.shift_id == shift_id,
                            Attendance.date >= eff_from,
                        )
                    )
                ).scalar() or 0
                if existing_att_cnt > 0:
                    raise AppException(
                        message=(
                            f"Cannot retroactively apply shift configuration from {eff_from.isoformat()}: "
                            f"{existing_att_cnt} attendance record(s) already exist on or after that date. "
                            "Use effective_from >= today to preserve historical records."
                        ),
                        status_code=409,
                    )

            # Seed baseline version v1 from existing shift state if legacy row has no versions yet
            existing_versions = list(
                (
                    await self.db.execute(
                        select(ShiftVersion)
                        .where(ShiftVersion.shift_id == shift_id)
                        .order_by(ShiftVersion.effective_from.asc(), ShiftVersion.version_number.asc())
                    )
                ).scalars().all()
            )
            if not existing_versions:
                baseline_start = min(date(1970, 1, 1), eff_from - timedelta(days=1))
                v1 = ShiftVersion(
                    shift_id=shift.id,
                    company_id=company_id,
                    version_number=1,
                    effective_from=baseline_start,
                    effective_to=eff_from - timedelta(days=1) if eff_from > baseline_start else None,
                    code=shift.code,
                    name=shift.name,
                    start_time=_to_time_obj(shift.start_time),
                    end_time=_to_time_obj(shift.end_time),
                    is_overnight=bool(shift.is_overnight),
                    duration_minutes=int(shift.duration_minutes or 480),
                    break_duration_minutes=int(shift.break_duration_minutes or 0),
                    grace_period_minutes=int(shift.grace_period_minutes or 0),
                    work_hours=float(shift.work_hours or 0.0),
                    is_night_shift=bool(shift.is_night_shift),
                    night_premium_percent=old_premium,
                    night_premium_fixed_paise=getattr(shift, "night_premium_fixed_paise", None),
                    split_shift_allowed=bool(getattr(shift, "split_shift_allowed", False)),
                    working_days=list(shift.working_days or ["Mon", "Tue", "Wed", "Thu", "Fri"]),
                    is_active=bool(shift.is_active),
                    created_by=updated_by,
                    change_reason="Baseline snapshot before edit",
                )
                self.db.add(v1)
                await self.db.flush()
                existing_versions = [v1]

            same_day_ver = next((v for v in existing_versions if v.effective_from == eff_from), None)
            next_ver_num = max(v.version_number for v in existing_versions) + 1
            if same_day_ver is not None:
                same_day_ver.code = new_code
                same_day_ver.name = new_name
                same_day_ver.start_time = new_start
                same_day_ver.end_time = new_end
                same_day_ver.is_overnight = new_is_overnight
                same_day_ver.duration_minutes = new_duration
                same_day_ver.break_duration_minutes = new_break
                same_day_ver.grace_period_minutes = new_grace
                same_day_ver.work_hours = new_work_hours
                same_day_ver.is_night_shift = new_is_night
                same_day_ver.night_premium_percent = new_premium
                same_day_ver.night_premium_fixed_paise = new_fixed_paise
                same_day_ver.split_shift_allowed = new_split_allowed
                same_day_ver.working_days = new_working_days
                same_day_ver.is_active = new_is_active
                if change_reason:
                    same_day_ver.change_reason = change_reason
                shift.version = int(shift.version or 1) + 1
            else:
                for prev_v in existing_versions:
                    if prev_v.effective_from < eff_from and (prev_v.effective_to is None or prev_v.effective_to >= eff_from):
                        prev_v.effective_to = eff_from - timedelta(days=1)
                later_ver = next((v for v in existing_versions if v.effective_from > eff_from), None)
                new_eff_to = (later_ver.effective_from - timedelta(days=1)) if later_ver else None
                new_ver = ShiftVersion(
                    shift_id=shift.id,
                    company_id=company_id,
                    version_number=next_ver_num,
                    effective_from=eff_from,
                    effective_to=new_eff_to,
                    code=new_code,
                    name=new_name,
                    start_time=new_start,
                    end_time=new_end,
                    is_overnight=new_is_overnight,
                    duration_minutes=new_duration,
                    break_duration_minutes=new_break,
                    grace_period_minutes=new_grace,
                    work_hours=new_work_hours,
                    is_night_shift=new_is_night,
                    night_premium_percent=new_premium,
                    night_premium_fixed_paise=new_fixed_paise,
                    split_shift_allowed=new_split_allowed,
                    working_days=new_working_days,
                    is_active=new_is_active,
                    created_by=updated_by,
                    change_reason=change_reason or "Shift timing/policy updated",
                )
                self.db.add(new_ver)
                shift.version = next_ver_num

        # Apply updates to active shift template
        shift.name = new_name
        shift.code = new_code
        shift.start_time = new_start
        shift.end_time = new_end
        shift.is_overnight = new_is_overnight
        shift.duration_minutes = new_duration
        shift.break_duration_minutes = new_break
        shift.grace_period_minutes = new_grace
        shift.work_hours = new_work_hours
        shift.is_night_shift = new_is_night
        shift.night_premium_percent = new_premium
        shift.night_premium_fixed_paise = new_fixed_paise
        shift.split_shift_allowed = new_split_allowed
        shift.department = new_dept
        shift.department_id = new_dept_id
        shift.branch_id = new_branch_id
        shift.working_days = new_working_days
        shift.is_active = new_is_active
        shift.is_default = new_is_default
        if "color" in updates and updates["color"] is not None:
            shift.color = updates["color"]
        if "description" in updates and updates["description"] is not None:
            shift.description = updates["description"]
        shift.updated_by = updated_by
        shift.updated_at = datetime.now(timezone.utc)

        if new_name.lower() != old_name.lower():
            await self.db.execute(
                Employee.__table__.update()
                .where(
                    and_(
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,
                        or_(
                            Employee.shift_id == shift_id,
                            func.lower(Employee.shift) == old_name.lower(),
                        ),
                    )
                )
                .values(shift=new_name, shift_id=shift_id)
            )

        self.db.add(
            create_audit_entry(
                action="SHIFT_UPDATED",
                company_id=company_id,
                user_id=updated_by,
                entity_type="shift",
                entity_id=str(shift.id),
                details=(
                    f"Updated shift '{shift.name}' (v{shift.version}, effective_from={eff_from.isoformat()})"
                    + (f" reason={change_reason}" if change_reason else "")
                ),
            )
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=updated_by,
            entity_type="shift",
            entity_id=str(shift.id),
            action="SHIFT_UPDATED",
            new_values={
                "version": shift.version,
                "effective_from": eff_from.isoformat(),
                "start_time": new_start.strftime("%H:%M"),
                "end_time": new_end.strftime("%H:%M"),
                "night_premium_percent": str(new_premium),
            },
            reason=change_reason,
        )
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise AppException(
                message="Shift update conflicts with existing shift name/code or default shift rule.",
                status_code=409,
            ) from exc
        await self.db.refresh(shift)
        await self._invalidate_cache_safe(company_id)
        return shift

    async def archive_shift(
        self,
        shift_id: uuid.UUID,
        company_id: uuid.UUID,
        *,
        actor_id: Optional[uuid.UUID] = None,
    ) -> Shift:
        """Archive (deactivate) a non-default shift without deleting historical references."""
        stmt = (
            select(Shift)
            .where(and_(Shift.id == shift_id, Shift.company_id == company_id, Shift.deleted_at.is_(None)))
            .with_for_update()
        )
        shift = (await self.db.execute(stmt)).scalars().first()
        if not shift:
            raise AppException(message="Shift not found.", status_code=404)
        if shift.is_default:
            raise AppException(
                message="Cannot archive the active default shift. Assign another default shift first.",
                status_code=409,
            )
        shift.is_active = False
        shift.updated_by = actor_id
        shift.updated_at = datetime.now(timezone.utc)
        self.db.add(
            create_audit_entry(
                action="SHIFT_ARCHIVED",
                company_id=company_id,
                user_id=actor_id,
                entity_type="shift",
                entity_id=str(shift.id),
                details=f"Archived shift '{shift.name}' ({shift.code})",
            )
        )
        await self.db.commit()
        await self.db.refresh(shift)
        await self._invalidate_cache_safe(company_id)
        return shift

    async def restore_shift(
        self,
        shift_id: uuid.UUID,
        company_id: uuid.UUID,
        *,
        actor_id: Optional[uuid.UUID] = None,
    ) -> Shift:
        """Restore an archived or soft-deleted shift."""
        stmt = (
            select(Shift)
            .where(and_(Shift.id == shift_id, Shift.company_id == company_id))
            .with_for_update()
        )
        shift = (await self.db.execute(stmt)).scalars().first()
        if not shift:
            raise AppException(message="Shift not found.", status_code=404)

        await self._check_duplicate_shift(company_id, shift.name, shift.code, exclude_id=shift_id)
        shift.deleted_at = None
        shift.is_active = True
        shift.updated_by = actor_id
        shift.updated_at = datetime.now(timezone.utc)
        self.db.add(
            create_audit_entry(
                action="SHIFT_RESTORED",
                company_id=company_id,
                user_id=actor_id,
                entity_type="shift",
                entity_id=str(shift.id),
                details=f"Restored shift '{shift.name}' ({shift.code})",
            )
        )
        await self.db.commit()
        await self.db.refresh(shift)
        await self._invalidate_cache_safe(company_id)
        return shift

    async def delete_shift(
        self,
        shift_id: uuid.UUID,
        company_id: uuid.UUID,
        reassign_to: Optional[uuid.UUID] = None,
        *,
        deleted_by: Optional[uuid.UUID] = None,
    ) -> Dict[str, Any]:
        """Safely soft-delete a shift after checking all assignment, employee, roster, and change-request refs."""
        stmt = (
            select(Shift)
            .where(and_(Shift.id == shift_id, Shift.company_id == company_id, Shift.deleted_at.is_(None)))
            .with_for_update()
        )
        shift = (await self.db.execute(stmt)).scalars().first()
        if not shift:
            raise AppException(message="Shift not found.", status_code=404)

        if shift.is_default:
            raise AppException(message="Cannot delete the active default shift.", status_code=409)

        tz = await get_company_tz(self.db, str(company_id))
        today = company_today(tz)

        # Inspect every reference table cleanly
        active_assignments = list(
            (
                await self.db.execute(
                    select(EmployeeShiftAssignment)
                    .where(
                        and_(
                            EmployeeShiftAssignment.shift_id == shift_id,
                            EmployeeShiftAssignment.company_id == company_id,
                            or_(
                                EmployeeShiftAssignment.effective_to.is_(None),
                                EmployeeShiftAssignment.effective_to >= today,
                            ),
                        )
                    )
                    .with_for_update()
                )
            ).scalars().all()
        )
        direct_employees = list(
            (
                await self.db.execute(
                    select(Employee)
                    .where(
                        and_(
                            Employee.company_id == company_id,
                            Employee.is_deleted == False,
                            or_(
                                Employee.shift_id == shift_id,
                                func.lower(Employee.shift) == shift.name.lower(),
                            ),
                        )
                    )
                    .with_for_update()
                )
            ).scalars().all()
        )
        future_roster_entries = list(
            (
                await self.db.execute(
                    select(ShiftPlanEntry)
                    .where(
                        and_(
                            ShiftPlanEntry.company_id == company_id,
                            ShiftPlanEntry.shift_id == shift_id,
                            ShiftPlanEntry.shift_date >= today,
                        )
                    )
                    .with_for_update()
                )
            ).scalars().all()
        )
        pending_requests = list(
            (
                await self.db.execute(
                    select(ShiftChangeRequest)
                    .where(
                        and_(
                            ShiftChangeRequest.company_id == company_id,
                            ShiftChangeRequest.requested_shift_id == shift_id,
                            ShiftChangeRequest.status == "PENDING",
                        )
                    )
                    .with_for_update()
                )
            ).scalars().all()
        )
        active_policies = list(
            (
                await self.db.execute(
                    select(ShiftAllowancePolicy)
                    .where(
                        and_(
                            ShiftAllowancePolicy.shift_id == shift_id,
                            ShiftAllowancePolicy.is_active == True,  # noqa: E712
                            or_(
                                ShiftAllowancePolicy.company_id == company_id,
                                ShiftAllowancePolicy.company_id.is_(None),
                            ),
                        )
                    )
                    .with_for_update()
                )
            ).scalars().all()
        )

        affected_emp_ids = {a.employee_id for a in active_assignments} | {e.id for e in direct_employees}
        has_refs = bool(
            affected_emp_ids or future_roster_entries or pending_requests or active_policies
        )
        hist_att_count = (
            await self.db.execute(
                select(func.count(Attendance.id)).where(
                    Attendance.company_id == company_id,
                    Attendance.shift_id == shift_id,
                )
            )
        ).scalar() or 0
        hist_roster_count = (
            await self.db.execute(
                select(func.count(ShiftPlanEntry.id)).where(
                    ShiftPlanEntry.company_id == company_id,
                    ShiftPlanEntry.shift_id == shift_id,
                )
            )
        ).scalar() or 0

        if (has_refs or hist_att_count > 0 or hist_roster_count > 0) and not reassign_to:
            raise AppException(
                message=(
                    f"Shift has active or historical references (employees={len(affected_emp_ids)}, "
                    f"assignments={len(active_assignments)}, future_rosters={len(future_roster_entries)}, "
                    f"historical_rosters={hist_roster_count}, historical_attendance={hist_att_count}, "
                    f"pending_requests={len(pending_requests)}, allowance_policies={len(active_policies)}). "
                    "Reassign them using reassign_to or deactivate/archive the shift instead."
                ),
                status_code=409,
            )

        reassigned_count = 0
        reassigned_draft_rosters = 0
        if reassign_to:
            if reassign_to == shift_id:
                raise AppException(message="Cannot reassign to the same shift.", status_code=400)
            target_shift = (
                await self.db.execute(
                    select(Shift)
                    .where(
                        and_(
                            Shift.id == reassign_to,
                            Shift.company_id == company_id,
                            Shift.is_active.is_(True),
                            Shift.deleted_at.is_(None),
                        )
                    )
                    .with_for_update()
                )
            ).scalars().first()
            if not target_shift:
                raise AppException(message="Reassign target shift not found or inactive.", status_code=404)

            # Reassign open/future assignments transactionally without violating uq_emp_shift_assign_one_open
            for a in active_assignments:
                if a.effective_from >= today:
                    a.shift_id = reassign_to
                    a.updated_at = datetime.now(timezone.utc)
                    a.notes = (
                        f"{a.notes} | Reassigned from {shift.name}" if a.notes else f"Reassigned from {shift.name}"
                    )
                else:
                    old_eff_to = a.effective_to
                    a.effective_to = today - timedelta(days=1)
                    a.updated_at = datetime.now(timezone.utc)
                    new_assign = EmployeeShiftAssignment(
                        company_id=a.company_id,
                        employee_id=a.employee_id,
                        shift_id=reassign_to,
                        effective_from=today,
                        effective_to=old_eff_to,
                        is_temporary=bool(getattr(a, "is_temporary", False)),
                        created_by=deleted_by or a.assigned_by,
                        assigned_by=deleted_by or a.assigned_by,
                        reason=f"Reassigned from deleted shift {shift.name}",
                        notes=f"Reassigned from deleted shift {shift.name}",
                    )
                    self.db.add(new_assign)

            for emp in direct_employees:
                emp.shift_id = reassign_to
                emp.shift = target_shift.name

            # Reassign ONLY unpublished/draft future roster entries; NEVER rewrite locked/published snapshots
            if future_roster_entries:
                plan_status_map = {
                    pid: st
                    for pid, st in (
                        await self.db.execute(
                            select(ShiftPlan.id, cast(ShiftPlan.status, String)).where(
                                ShiftPlan.company_id == company_id,
                                ShiftPlan.id.in_(list({e.plan_id for e in future_roster_entries})),
                            )
                        )
                    ).all()
                }
                for entry in future_roster_entries:
                    if plan_status_map.get(entry.plan_id) == ShiftPlanStatus.DRAFT.value and not entry.is_published_active:
                        entry.shift_id = reassign_to
                        entry.shift_code = target_shift.code
                        entry.shift_name = target_shift.name
                        entry.start_time = target_shift.start_time
                        entry.end_time = target_shift.end_time
                        entry.updated_by = deleted_by
                        entry.updated_at = datetime.now(timezone.utc)
                        reassigned_draft_rosters += 1

            for req in pending_requests:
                req.status = "REJECTED"
                req.reviewed_by = deleted_by
                req.reviewed_at = datetime.now(timezone.utc)
                req.review_note = f"Requested shift '{shift.name}' was deleted."

            for pol in active_policies:
                pol.shift_id = reassign_to

            reassigned_count = len(affected_emp_ids)

        shift.deleted_at = datetime.now(timezone.utc)
        shift.is_active = False
        shift.updated_by = deleted_by
        shift.updated_at = datetime.now(timezone.utc)

        self.db.add(
            create_audit_entry(
                action="SHIFT_DELETED",
                company_id=company_id,
                user_id=deleted_by,
                entity_type="shift",
                entity_id=str(shift.id),
                details=f"Soft-deleted shift '{shift.name}' (reassigned_count={reassigned_count})",
            )
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=deleted_by,
            entity_type="shift",
            entity_id=str(shift.id),
            action="SHIFT_DELETED",
            new_values={"reassign_to": str(reassign_to) if reassign_to else None, "reassigned_count": reassigned_count},
        )
        await self.db.commit()
        await self._invalidate_cache_safe(company_id)

        return {
            "deleted": True,
            "reassigned_count": reassigned_count,
            "reassigned_rosters": reassigned_draft_rosters,
        }

    async def deactivate_shift(
        self,
        shift_id: uuid.UUID,
        company_id: uuid.UUID,
        *,
        actor_id: Optional[uuid.UUID] = None,
        reason: Optional[str] = None,
    ) -> Shift:
        """Safely deactivate a shift preserving all historical snapshots and versions (R09)."""
        shift = await self.archive_shift(shift_id, company_id, actor_id=actor_id)
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_id,
            entity_type="shift",
            entity_id=str(shift.id),
            action="SHIFT_DEACTIVATED",
            reason=reason,
        )
        await self.db.commit()
        return shift

    async def reassign_shift(
        self,
        source_shift_id: uuid.UUID,
        target_shift_id: uuid.UUID,
        company_id: uuid.UUID,
        *,
        actor_id: Optional[uuid.UUID] = None,
        effective_date: Optional[date] = None,
        deactivate_source: bool = False,
    ) -> Dict[str, Any]:
        """Reassign active employee assignments and draft rosters from one shift to another (R09)."""
        if source_shift_id == target_shift_id:
            raise AppException(message="Source and target shifts must differ.", status_code=400)
        src = (
            await self.db.execute(
                select(Shift)
                .where(Shift.id == source_shift_id, Shift.company_id == company_id, Shift.deleted_at.is_(None))
                .with_for_update()
            )
        ).scalars().first()
        tgt = (
            await self.db.execute(
                select(Shift)
                .where(
                    Shift.id == target_shift_id,
                    Shift.company_id == company_id,
                    Shift.deleted_at.is_(None),
                    Shift.is_active == True,  # noqa: E712
                )
                .with_for_update()
            )
        ).scalars().first()
        if not src:
            raise AppException(message="Source shift not found.", status_code=404)
        if not tgt:
            raise AppException(message="Target replacement shift not found or inactive.", status_code=404)

        tz = await get_company_tz(self.db, str(company_id))
        eff = effective_date or company_today(tz)
        today = company_today(tz)
        if deactivate_source and eff > today:
            raise AppException(
                message="A shift with a future reassignment cannot be deactivated before its effective date.",
                status_code=409,
            )
        await assert_attendance_period_editable(
            self.db, company_id, eff, action="reassign employee shift"
        )
        await self._assert_interval_unlocked(company_id, eff, None)
        active_assigns = list(
            (
                await self.db.execute(
                    select(EmployeeShiftAssignment)
                    .where(
                        EmployeeShiftAssignment.company_id == company_id,
                        EmployeeShiftAssignment.shift_id == source_shift_id,
                        or_(EmployeeShiftAssignment.effective_to.is_(None), EmployeeShiftAssignment.effective_to >= eff),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        direct_emps = list(
            (
                await self.db.execute(
                    select(Employee)
                    .where(Employee.company_id == company_id, Employee.shift_id == source_shift_id, Employee.is_deleted == False)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        target_versions = list((await self.db.execute(
            select(ShiftVersion)
            .where(ShiftVersion.company_id == company_id, ShiftVersion.shift_id == target_shift_id)
            .order_by(ShiftVersion.effective_from.desc(), ShiftVersion.version_number.desc())
        )).scalars().all())

        def target_version_id(on_date: date) -> Optional[uuid.UUID]:
            return next((v.id for v in target_versions
                         if v.effective_from <= on_date and
                         (v.effective_to is None or v.effective_to >= on_date)), None)

        affected_rosters = (await self.db.execute(
            select(ShiftPlanEntry, ShiftPlan)
            .join(ShiftPlan, ShiftPlan.id == ShiftPlanEntry.plan_id)
            .where(
                ShiftPlanEntry.company_id == company_id,
                ShiftPlan.company_id == company_id,
                ShiftPlanEntry.shift_id == source_shift_id,
                ShiftPlanEntry.shift_date >= eff,
                ShiftPlanEntry.cancelled_at.is_(None),
            )
            .order_by(ShiftPlanEntry.id.asc())
            .with_for_update()
        )).all()
        for entry, plan in affected_rosters:
            if plan.status != ShiftPlanStatus.DRAFT or entry.is_published_active:
                raise AppException(
                    message="Published or locked roster requires an authorized amendment.",
                    status_code=409,
                )
            entry.shift_id = target_shift_id
            entry.shift_version_id = target_version_id(entry.shift_date)
            entry.shift_code = tgt.code
            entry.shift_name = tgt.name
            entry.start_time = _to_time_obj(tgt.start_time)
            entry.end_time = _to_time_obj(tgt.end_time)
            entry.is_overnight = bool(tgt.is_overnight)
            entry.break_duration_minutes = tgt.break_duration_minutes
            entry.night_premium_percent = tgt.night_premium_percent
            entry.updated_by = actor_id

        for a in active_assigns:
            if a.effective_from >= eff:
                a.shift_id = target_shift_id
                a.shift_version_id = target_version_id(a.effective_from)
                a.updated_at = datetime.now(timezone.utc)
            else:
                old_to = a.effective_to
                a.effective_to = eff - timedelta(days=1)
                self.db.add(
                    EmployeeShiftAssignment(
                        company_id=company_id,
                        employee_id=a.employee_id,
                        shift_id=target_shift_id,
                        shift_version_id=target_version_id(eff),
                        effective_from=eff,
                        effective_to=old_to,
                        is_temporary=bool(getattr(a, "is_temporary", False)),
                        created_by=actor_id,
                        assigned_by=actor_id,
                        reason=f"Reassigned from {src.name} to {tgt.name}",
                    )
                )
        for e in direct_emps:
            if eff <= today:
                e.shift_id = target_shift_id
                e.shift = tgt.name
        if deactivate_source and not src.is_default:
            src.is_active = False
            src.updated_by = actor_id
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_id,
            entity_type="shift",
            entity_id=str(source_shift_id),
            action="SHIFT_REASSIGNED",
            new_values={
                "target_shift_id": str(target_shift_id),
                "reassigned_assignments": len(active_assigns),
                "reassigned_employees": len(direct_emps) if eff <= today else 0,
                "deactivated_source": bool(deactivate_source and not src.is_default),
                "draft_roster_entries": len(affected_rosters),
            },
        )
        await self.db.commit()
        await self._invalidate_cache_safe(company_id)
        return {
            "source_shift_id": str(source_shift_id),
            "target_shift_id": str(target_shift_id),
            "reassigned_assignments": len(active_assigns),
            "reassigned_employees": len(direct_emps) if eff <= today else 0,
            "draft_roster_entries": len(affected_rosters),
            "effective_date": eff.isoformat(),
        }

    async def get_shift(self, shift_id: uuid.UUID, company_id: uuid.UUID) -> Optional[Shift]:
        stmt = select(Shift).where(
            and_(Shift.id == shift_id, Shift.company_id == company_id, Shift.deleted_at.is_(None))
        )
        result = await self.db.execute(stmt)
        return result.scalars().first()

    async def list_shift_versions(self, shift_id: uuid.UUID, company_id: uuid.UUID) -> List[ShiftVersion]:
        shift = (
            await self.db.execute(
                select(Shift).where(Shift.id == shift_id, Shift.company_id == company_id)
            )
        ).scalars().first()
        if not shift:
            raise AppException(message="Shift not found.", status_code=404)
        stmt = (
            select(ShiftVersion)
            .where(ShiftVersion.shift_id == shift_id, ShiftVersion.company_id == company_id)
            .order_by(ShiftVersion.version_number.desc(), ShiftVersion.effective_from.desc())
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def list_shifts(
        self,
        company_id: uuid.UUID,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        night_shift: Optional[bool] = None,
        page: int = 1,
        limit: int = 20,
    ) -> Tuple[List[Shift], int]:
        stmt = select(Shift).where(and_(Shift.company_id == company_id, Shift.deleted_at.is_(None)))

        if search:
            stmt = stmt.where(
                or_(
                    Shift.name.ilike(f"%{search}%"),
                    Shift.code.ilike(f"%{search}%"),
                )
            )
        if is_active is not None:
            stmt = stmt.where(Shift.is_active == is_active)
        if night_shift is not None:
            stmt = stmt.where(Shift.is_night_shift == night_shift)

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await self.db.execute(count_stmt)).scalar() or 0

        stmt = stmt.order_by(Shift.is_default.desc(), Shift.name).offset((page - 1) * limit).limit(limit)
        shifts = list((await self.db.execute(stmt)).scalars().all())

        # Batch employee counts (zero N+1) across active ShiftAssignments + legacy Employee pointers
        if shifts:
            counts_by_shift = await self._batch_assigned_counts(company_id, shifts)
            for s in shifts:
                s._assigned_employees_count = counts_by_shift.get(s.id, 0)

        return shifts, total

    async def _batch_assigned_counts(self, company_id: uuid.UUID, shifts: List[Shift]) -> Dict[uuid.UUID, int]:
        """Compute distinct employee count per shift in 2 bounded queries (assignments + employee pointers)."""
        tz = await get_company_tz(self.db, str(company_id))
        today = company_today(tz)
        shift_ids = [s.id for s in shifts]
        name_to_id = {s.name.strip().lower(): s.id for s in shifts if s.name}

        members: Dict[uuid.UUID, set[uuid.UUID]] = {sid: set() for sid in shift_ids}

        assign_rows = (
            await self.db.execute(
                select(EmployeeShiftAssignment.shift_id, EmployeeShiftAssignment.employee_id)
                .join(Employee, Employee.id == EmployeeShiftAssignment.employee_id)
                .where(
                    EmployeeShiftAssignment.company_id == company_id,
                    EmployeeShiftAssignment.shift_id.in_(shift_ids),
                    EmployeeShiftAssignment.effective_from <= today,
                    or_(
                        EmployeeShiftAssignment.effective_to.is_(None),
                        EmployeeShiftAssignment.effective_to >= today,
                    ),
                    Employee.is_deleted == False,
                    Employee.is_active == True,
                )
            )
        ).all()
        for sid, emp_id in assign_rows:
            if sid in members:
                members[sid].add(emp_id)

        emp_rows = (
            await self.db.execute(
                select(Employee.id, Employee.shift_id, Employee.shift).where(
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                    Employee.is_active == True,
                    func.upper(Employee.status) == "ACTIVE",
                )
            )
        ).all()
        for emp_id, emp_shift_id, emp_shift_name in emp_rows:
            if emp_shift_id in members:
                members[emp_shift_id].add(emp_id)
            elif emp_shift_name:
                sid = name_to_id.get(str(emp_shift_name).strip().lower())
                if sid in members:
                    members[sid].add(emp_id)

        return {sid: len(emps) for sid, emps in members.items()}

    async def get_active_shifts_options(self, company_id: uuid.UUID) -> List[Shift]:
        stmt = select(Shift).where(
            and_(
                Shift.company_id == company_id,
                Shift.is_active.is_(True),
                Shift.deleted_at.is_(None),
            )
        ).order_by(Shift.is_default.desc(), Shift.name)
        return list((await self.db.execute(stmt)).scalars().all())

    # ─────────────────────────────────────────────────────────────────────────
    # Overlap-Safe Effective Shift Assignments
    # ─────────────────────────────────────────────────────────────────────────

    async def assign_shift(
        self,
        company_id: uuid.UUID,
        shift_id: uuid.UUID,
        employee_ids: List[uuid.UUID],
        effective_date: date,
        assigned_by: Optional[uuid.UUID],
        notes: Optional[str] = None,
        *,
        effective_to: Optional[date] = None,
        is_temporary: bool = False,
        reason: Optional[str] = None,
        strict_conflicts: bool = False,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """Assign a shift (permanent or bounded temporary override) with overlap and eligibility guards."""
        if effective_to is not None and effective_to < effective_date:
            raise AppException(message="effective_to must be on or after effective_date.", status_code=400)
        if is_temporary and effective_to is None:
            raise AppException(
                message="Temporary shift assignments require an explicit effective_to end date.",
                status_code=400,
            )

        shift = (
            await self.db.execute(
                select(Shift).where(and_(Shift.id == shift_id, Shift.company_id == company_id))
            )
        ).scalars().first()
        if not shift or shift.deleted_at is not None:
            raise AppException(message="Shift not found.", status_code=404)
        if not shift.is_active:
            raise AppException(message="Cannot assign an inactive or archived shift.", status_code=409)

        await assert_attendance_period_editable(
            self.db,
            company_id,
            effective_date,
            action="assign employee shift",
        )
        await self._assert_interval_unlocked(company_id, effective_date, effective_to)

        tz = await get_company_tz(self.db, str(company_id))
        today = company_today(tz)
        unique_emp_ids = sorted(set(employee_ids))

        # Determine active ShiftVersion on effective_date for snapshot traceability (R08)
        eff_ver = (
            await self.db.execute(
                select(ShiftVersion)
                .where(
                    ShiftVersion.company_id == company_id,
                    ShiftVersion.shift_id == shift_id,
                    ShiftVersion.effective_from <= effective_date,
                    or_(ShiftVersion.effective_to.is_(None), ShiftVersion.effective_to >= effective_date),
                )
                .order_by(ShiftVersion.effective_from.desc(), ShiftVersion.version_number.desc())
            )
        ).scalars().first()

        # Lock target Employee rows in deterministic UUID order to prevent deadlocks (R19)
        valid_employees = list(
            (
                await self.db.execute(
                    select(Employee)
                    .where(
                        and_(
                            Employee.id.in_(unique_emp_ids),
                            Employee.company_id == company_id,
                            Employee.is_deleted == False,
                        )
                    )
                    .order_by(Employee.id.asc())
                    .with_for_update()
                )
            ).scalars().all()
        )
        emp_by_id = {e.id: e for e in valid_employees}
        valid_id_list = list(emp_by_id.keys())
        exit_map = await load_active_exit_map(self.db, company_id, valid_id_list)
        org_policy = await get_effective_roster_policy(self.db, company_id)

        # Batch fetch existing assignments & nearby rosters for all target employees
        existing_assigns_by_emp: Dict[uuid.UUID, List[EmployeeShiftAssignment]] = {eid: [] for eid in valid_id_list}
        ref_shift_ids: set[uuid.UUID] = {shift_id}
        if valid_id_list:
            all_assigns = list(
                (
                    await self.db.execute(
                        select(EmployeeShiftAssignment)
                        .where(
                            EmployeeShiftAssignment.company_id == company_id,
                            EmployeeShiftAssignment.employee_id.in_(valid_id_list),
                        )
                        .order_by(EmployeeShiftAssignment.effective_from.asc())
                        .with_for_update()
                    )
                ).scalars().all()
            )
            for a in all_assigns:
                existing_assigns_by_emp[a.employee_id].append(a)
                ref_shift_ids.add(a.shift_id)

        adj_rosters_by_emp_date: Dict[Tuple[uuid.UUID, date], ShiftPlanEntry] = {}
        if valid_id_list:
            check_dates = {effective_date - timedelta(days=1), effective_date}
            if effective_to is not None:
                check_dates.add(effective_to + timedelta(days=1))
            adj_rows = (
                await self.db.execute(
                    select(ShiftPlanEntry)
                    .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                    .where(
                        ShiftPlanEntry.company_id == company_id,
                        ShiftPlanEntry.employee_id.in_(valid_id_list),
                        ShiftPlanEntry.shift_date.in_(check_dates),
                        cast(ShiftPlanEntry.approval_status, String) == EntryApprovalStatus.APPROVED.value,
                        cast(ShiftPlan.status, String) == ShiftPlanStatus.PUBLISHED.value,
                    )
                )
            ).scalars().all()
            for r in adj_rows:
                adj_rosters_by_emp_date[(r.employee_id, r.shift_date)] = r
                if r.shift_id:
                    ref_shift_ids.add(r.shift_id)

        shifts_by_id: Dict[uuid.UUID, Shift] = {
            s.id: s
            for s in (
                await self.db.execute(
                    select(Shift).where(Shift.company_id == company_id, Shift.id.in_(ref_shift_ids))
                )
            ).scalars().all()
        }

        skipped: List[Dict[str, Any]] = []
        created_assignments: List[EmployeeShiftAssignment] = []
        notifiable_user_ids: List[uuid.UUID] = []

        target_start_t = _to_time_obj(shift.start_time)
        target_end_t = _to_time_obj(shift.end_time)
        target_overnight_end_min = _end_minutes_on_next_day(target_start_t, target_end_t)
        target_wd = set(shift.working_days or ["Mon", "Tue", "Wed", "Thu", "Fri"])

        for emp_id in unique_emp_ids:
            emp = emp_by_id.get(emp_id)
            if emp is None:
                skipped.append(
                    {"employee_id": emp_id, "reason": "INVALID_EMPLOYEE", "detail": "Employee not found in this company."}
                )
                continue

            elig_ok, elig_msg = evaluate_employee_eligibility(
                emp, effective_date, policy=org_policy, exit_record=exit_map.get(emp_id)
            )
            if not elig_ok:
                skipped.append({"employee_id": emp_id, "reason": "INELIGIBLE_EMPLOYEE", "detail": elig_msg})
                continue
            if effective_to is not None:
                end_ok, end_msg = evaluate_employee_eligibility(
                    emp, effective_to, policy=org_policy, exit_record=exit_map.get(emp_id)
                )
                if not end_ok:
                    skipped.append({"employee_id": emp_id, "reason": "INELIGIBLE_EMPLOYEE", "detail": end_msg})
                    continue

            emp_assigns = existing_assigns_by_emp.get(emp_id, [])
            same_tier_assigns = [a for a in emp_assigns if bool(getattr(a, "is_temporary", False)) == bool(is_temporary)]

            # Check for exact/covering duplicate within same tier (permanent vs temporary)
            covering = [
                a for a in same_tier_assigns
                if a.effective_from <= effective_date and (a.effective_to is None or a.effective_to >= (effective_to or effective_date))
            ]
            if any(a.shift_id == shift_id for a in covering):
                skipped.append(
                    {"employee_id": emp_id, "reason": "ALREADY_ASSIGNED", "detail": "Employee is already assigned to this shift for this period."}
                )
                continue

            # Detect interval intersections ONLY within same tier so temporary overrides preserve underlying permanent shift (R06)
            overlapping = [
                a for a in same_tier_assigns if _ranges_overlap(a.effective_from, a.effective_to, effective_date, effective_to)
            ]

            handover_to_close: Optional[EmployeeShiftAssignment] = None
            if len(overlapping) == 1:
                only = overlapping[0]
                if not is_temporary and effective_to is None and only.effective_to is None and only.effective_from < effective_date:
                    handover_to_close = only
                else:
                    skipped.append(
                        {
                            "employee_id": emp_id,
                            "reason": "OVERLAPPING_ASSIGNMENT",
                            "detail": (
                                f"Overlaps existing {'temporary' if is_temporary else 'permanent'} assignment "
                                f"({only.effective_from.isoformat()} to "
                                f"{only.effective_to.isoformat() if only.effective_to else 'open'})."
                            ),
                        }
                    )
                    continue
            elif len(overlapping) > 1:
                skipped.append(
                    {
                        "employee_id": emp_id,
                        "reason": "OVERLAPPING_ASSIGNMENT",
                        "detail": "Requested dates overlap multiple existing shift assignments.",
                    }
                )
                continue

            prior_perm_id: Optional[uuid.UUID] = None
            if is_temporary:
                perm_match = next(
                    (
                        a for a in emp_assigns
                        if not getattr(a, "is_temporary", False)
                        and a.effective_from <= effective_date
                        and (a.effective_to is None or a.effective_to >= effective_date)
                    ),
                    None,
                )
                prior_perm_id = perm_match.id if perm_match else None

            # Check cross-midnight boundary double-booking with previous day (effective_date - 1)
            prev_day = effective_date - timedelta(days=1)
            prev_conflict = self._check_prev_day_overnight_collision(
                emp_id=emp_id,
                prev_day=prev_day,
                target_date=effective_date,
                target_start_t=target_start_t,
                target_wd=target_wd,
                handover_to_close=handover_to_close,
                emp_assigns=emp_assigns,
                adj_rosters=adj_rosters_by_emp_date,
                shifts_by_id=shifts_by_id,
            )
            if prev_conflict:
                skipped.append({"employee_id": emp_id, "reason": "OVERNIGHT_OVERLAP_CONFLICT", "detail": prev_conflict})
                continue

            # Check next-day overnight bleed when effective_to is bounded and shift is overnight
            if effective_to is not None and target_overnight_end_min is not None:
                next_day = effective_to + timedelta(days=1)
                if effective_to.strftime("%a") in target_wd:
                    next_conflict = self._check_next_day_overnight_collision(
                        emp_id=emp_id,
                        next_day=next_day,
                        overnight_end_min=target_overnight_end_min,
                        emp_assigns=emp_assigns,
                        adj_rosters=adj_rosters_by_emp_date,
                        shifts_by_id=shifts_by_id,
                    )
                    if next_conflict:
                        skipped.append({"employee_id": emp_id, "reason": "OVERNIGHT_OVERLAP_CONFLICT", "detail": next_conflict})
                        continue

            # All checks passed: close open handover if applicable and add new assignment
            if handover_to_close is not None:
                handover_to_close.effective_to = effective_date - timedelta(days=1)
                handover_to_close.updated_at = datetime.now(timezone.utc)

            assignment = EmployeeShiftAssignment(
                company_id=company_id,
                employee_id=emp_id,
                shift_id=shift_id,
                shift_version_id=eff_ver.id if eff_ver else None,
                effective_from=effective_date,
                effective_to=effective_to,
                is_temporary=bool(is_temporary),
                prior_assignment_id=prior_perm_id,
                reason=reason or notes,
                created_by=assigned_by,
                assigned_by=assigned_by,
                notes=notes,
            )
            self.db.add(assignment)
            created_assignments.append(assignment)

            if not is_temporary and effective_date <= today and (effective_to is None or effective_to >= today):
                emp.shift_id = shift_id
                emp.shift = shift.name

            if emp.user_id:
                notifiable_user_ids.append(emp.user_id)

        if strict_conflicts and skipped:
            await self.db.rollback()
            raise AppException(
                message=f"Shift assignment rejected due to conflicts: {skipped[0]['reason']} ({skipped[0].get('detail', '')})",
                status_code=409,
            )

        if created_assignments:
            await self.db.flush()
            self.db.add(
                create_audit_entry(
                    action="SHIFT_ASSIGNED",
                    company_id=company_id,
                    user_id=assigned_by,
                    entity_type="shift",
                    entity_id=str(shift_id),
                    details=f"Assigned shift '{shift.name}' ({'temporary' if is_temporary else 'permanent'}) to {len(created_assignments)} employee(s) effective {effective_date.isoformat()}",
                )
            )
            record_roster_audit(
                self.db,
                company_id=company_id,
                actor_id=assigned_by,
                entity_type="shift_assignment",
                entity_id=str(shift_id),
                action="TEMP_SHIFT_ASSIGNED" if is_temporary else "SHIFT_ASSIGNED",
                new_values={
                    "employee_ids": [str(a.employee_id) for a in created_assignments],
                    "effective_from": effective_date.isoformat(),
                    "effective_to": effective_to.isoformat() if effective_to else None,
                    "is_temporary": bool(is_temporary),
                },
                reason=reason or notes,
            )
            if notifiable_user_ids:
                await enqueue_roster_notification(
                    self.db,
                    company_id=company_id,
                    event_type="roster.shift.assigned",
                    dedupe_key=f"shift_assign:{shift_id}:{effective_date}:{effective_to or 'open'}:{','.join(str(a.id) for a in created_assignments)}",
                    recipient_user_ids=notifiable_user_ids,
                    title=f"{'Temporary ' if is_temporary else ''}Shift Assigned: {shift.name}",
                    body=(
                        f"You have been assigned to '{shift.name}' effective {effective_date.isoformat()}"
                        + (f" until {effective_to.isoformat()}." if effective_to else ".")
                    ),
                    link="/attendance/shifts",
                    entity_type="shift",
                    entity_id=str(shift_id),
                    actor_id=assigned_by,
                )
            try:
                from app.services import notification_service
                await notification_service.notify(
                    self.db,
                    company_id=company_id,
                    recipient_ids=notifiable_user_ids,
                    type="SHIFT_ASSIGNED",
                    category="attendance",
                    module="shifts",
                    title=f"Shift Assigned: {shift.name}",
                    body=(
                        f"You have been assigned to '{shift.name}' "
                        f"({_to_time_obj(shift.start_time).strftime('%H:%M')}-{_to_time_obj(shift.end_time).strftime('%H:%M')}) "
                        f"effective {effective_date.isoformat()}."
                    ),
                    link="/attendance/shifts",
                    actor_id=assigned_by,
                )
            except Exception as notify_exc:
                logger.warning("Shift assignment notification skipped: %s", notify_exc)

        if commit:
            try:
                await self.db.commit()
            except IntegrityError as exc:
                await self.db.rollback()
                raise AppException(
                    message="Concurrent shift assignment conflict detected for one or more employees.",
                    status_code=409,
                ) from exc
            await self._invalidate_cache_safe(company_id)

        return {
            "assigned_count": len(created_assignments),
            "skipped": skipped,
            "effective_date": effective_date,
            "effective_to": effective_to,
            "assignments": created_assignments,
        }

    def _check_prev_day_overnight_collision(
        self,
        *,
        emp_id: uuid.UUID,
        prev_day: date,
        target_date: date,
        target_start_t: time,
        target_wd: set[str],
        handover_to_close: Optional[EmployeeShiftAssignment],
        emp_assigns: List[EmployeeShiftAssignment],
        adj_rosters: Dict[Tuple[uuid.UUID, date], ShiftPlanEntry],
        shifts_by_id: Dict[uuid.UUID, Shift],
    ) -> Optional[str]:
        if target_date.strftime("%a") not in target_wd:
            return None
        target_start_min = target_start_t.hour * 60 + target_start_t.minute

        # 1) Check published roster entry on prev_day first
        prev_roster = adj_rosters.get((emp_id, prev_day))
        if prev_roster is not None:
            st_val = prev_roster.shift_type.value if isinstance(prev_roster.shift_type, ShiftType) else str(prev_roster.shift_type or "DAY")
            if st_val in _OFF_SHIFT_TYPE_VALUES:
                return None
            rs = prev_roster.start_time
            re_t = prev_roster.end_time
            if rs is None or re_t is None:
                ref_s = shifts_by_id.get(prev_roster.shift_id) if prev_roster.shift_id else None
                if ref_s:
                    rs = _to_time_obj(ref_s.start_time)
                    re_t = _to_time_obj(ref_s.end_time)
            if rs and re_t:
                prev_end_min = _end_minutes_on_next_day(rs, re_t)
                if prev_end_min is not None and target_start_min < prev_end_min:
                    return (
                        f"Overnight roster on {prev_day.isoformat()} ends at {re_t.strftime('%H:%M')} on "
                        f"{target_date.isoformat()}, overlapping new start {target_start_t.strftime('%H:%M')}."
                    )
            return None

        # 2) Otherwise check effective assignment on prev_day
        prev_assign = handover_to_close
        if prev_assign is None:
            prev_assign = next(
                (
                    a
                    for a in emp_assigns
                    if a.effective_from <= prev_day and (a.effective_to is None or a.effective_to >= prev_day)
                ),
                None,
            )
        if prev_assign is not None:
            prev_shift = shifts_by_id.get(prev_assign.shift_id)
            if prev_shift and prev_shift.is_overnight:
                prev_wd = set(prev_shift.working_days or ["Mon", "Tue", "Wed", "Thu", "Fri"])
                if prev_day.strftime("%a") in prev_wd:
                    ps = _to_time_obj(prev_shift.start_time)
                    pe = _to_time_obj(prev_shift.end_time)
                    prev_end_min = _end_minutes_on_next_day(ps, pe)
                    if prev_end_min is not None and target_start_min < prev_end_min:
                        return (
                            f"Previous overnight shift '{prev_shift.name}' active on {prev_day.isoformat()} ends at "
                            f"{pe.strftime('%H:%M')} on {target_date.isoformat()}, overlapping new start {target_start_t.strftime('%H:%M')}."
                        )
        return None

    def _check_next_day_overnight_collision(
        self,
        *,
        emp_id: uuid.UUID,
        next_day: date,
        overnight_end_min: int,
        emp_assigns: List[EmployeeShiftAssignment],
        adj_rosters: Dict[Tuple[uuid.UUID, date], ShiftPlanEntry],
        shifts_by_id: Dict[uuid.UUID, Shift],
    ) -> Optional[str]:
        next_roster = adj_rosters.get((emp_id, next_day))
        if next_roster is not None:
            st_val = next_roster.shift_type.value if isinstance(next_roster.shift_type, ShiftType) else str(next_roster.shift_type or "DAY")
            if st_val in _OFF_SHIFT_TYPE_VALUES:
                return None
            ns = next_roster.start_time
            if ns is None and next_roster.shift_id and next_roster.shift_id in shifts_by_id:
                ns = _to_time_obj(shifts_by_id[next_roster.shift_id].start_time)
            if ns and (ns.hour * 60 + ns.minute) < overnight_end_min:
                return f"Overnight shift end collides with published roster starting at {ns.strftime('%H:%M')} on {next_day.isoformat()}."
            return None

        next_assign = next(
            (
                a
                for a in emp_assigns
                if a.effective_from <= next_day and (a.effective_to is None or a.effective_to >= next_day)
            ),
            None,
        )
        if next_assign is not None:
            next_shift = shifts_by_id.get(next_assign.shift_id)
            if next_shift and next_day.strftime("%a") in set(next_shift.working_days or []):
                ns = _to_time_obj(next_shift.start_time)
                if (ns.hour * 60 + ns.minute) < overnight_end_min:
                    return f"Overnight shift end collides with '{next_shift.name}' starting at {ns.strftime('%H:%M')} on {next_day.isoformat()}."
        return None

    async def get_assigned_employees(
        self,
        shift_id: uuid.UUID,
        company_id: uuid.UUID,
        page: int = 1,
        limit: int = 20,
        allowed_employee_ids: Optional[set[uuid.UUID]] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        shift = await self.get_shift(shift_id, company_id)
        if not shift:
            raise AppException(message="Shift not found.", status_code=404)

        tz = await get_company_tz(self.db, str(company_id))
        today = company_today(tz)

        scope_conditions = [
            EmployeeShiftAssignment.shift_id == shift_id,
            EmployeeShiftAssignment.company_id == company_id,
            Employee.company_id == company_id,
            Employee.is_deleted == False,
            or_(
                EmployeeShiftAssignment.effective_to.is_(None),
                EmployeeShiftAssignment.effective_to >= today,
            ),
        ]
        if allowed_employee_ids is not None:
            scope_conditions.append(Employee.id.in_(allowed_employee_ids))

        stmt = (
            select(EmployeeShiftAssignment, Employee)
            .join(Employee, EmployeeShiftAssignment.employee_id == Employee.id)
            .where(*scope_conditions)
            .order_by(EmployeeShiftAssignment.effective_from.desc(), Employee.first_name.asc(), Employee.id.asc(), EmployeeShiftAssignment.id.asc())
        )
        total = (await self.db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
        rows = (await self.db.execute(stmt.offset((page - 1) * limit).limit(limit))).all()

        items = [
            {
                "id": emp.id,
                "assignment_id": assign.id,
                "employee_id": emp.employee_id,
                "first_name": emp.first_name,
                "last_name": emp.last_name,
                "department": emp.department or "",
                "designation": emp.designation or "",
                "branch": emp.branch,
                "effective_from": assign.effective_from,
                "effective_to": assign.effective_to,
            }
            for assign, emp in rows
        ]
        return items, int(total)

    async def get_employee_assignments(
        self, employee_id: uuid.UUID, company_id: uuid.UUID
    ) -> List[Dict[str, Any]]:
        """List chronological effective-dated shift assignments for an employee in company scope."""
        emp = (
            await self.db.execute(
                select(Employee).where(
                    Employee.id == employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                )
            )
        ).scalars().first()
        if not emp:
            raise AppException(message="Employee not found.", status_code=404)

        rows = (
            await self.db.execute(
                select(EmployeeShiftAssignment, Shift)
                .join(Shift, EmployeeShiftAssignment.shift_id == Shift.id)
                .where(
                    EmployeeShiftAssignment.company_id == company_id,
                    EmployeeShiftAssignment.employee_id == employee_id,
                )
                .order_by(EmployeeShiftAssignment.effective_from.desc())
            )
        ).all()

        return [
            {
                "id": str(assign.id),
                "shift_id": str(assign.shift_id),
                "shift_name": shift.name,
                "shift_code": shift.code,
                "start_time": _to_time_obj(shift.start_time).strftime("%H:%M"),
                "end_time": _to_time_obj(shift.end_time).strftime("%H:%M"),
                "is_overnight": bool(shift.is_overnight),
                "effective_from": assign.effective_from.isoformat(),
                "effective_to": assign.effective_to.isoformat() if assign.effective_to else None,
                "notes": assign.notes,
            }
            for assign, shift in rows
        ]

    # ─────────────────────────────────────────────────────────────────────────
    # Shift Change Requests (Separated from Roster until Approval)
    # ─────────────────────────────────────────────────────────────────────────

    async def create_change_request(
        self,
        company_id: uuid.UUID,
        employee_id: uuid.UUID,
        requested_shift_id: uuid.UUID,
        effective_date: date,
        reason: str,
        *,
        end_date: Optional[date] = None,
        target_roster_entry_id: Optional[uuid.UUID] = None,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> ShiftChangeRequest:
        emp = (
            await self.db.execute(
                select(Employee).where(
                    Employee.id == employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                    Employee.is_active == True,
                ).with_for_update()
            )
        ).scalars().first()
        if not emp:
            raise AppException(message="Active employee not found in this company.", status_code=404)

        tz = await get_company_tz(self.db, str(company_id))
        today = company_today(tz)
        if effective_date < today:
            raise AppException(
                message="Shift change request effective_date cannot be in the past.",
                status_code=400,
            )
        if end_date is not None and end_date < effective_date:
            raise AppException(message="end_date must be >= effective_date.", status_code=400)

        shift = await self.get_shift(requested_shift_id, company_id)
        if not shift or not shift.is_active:
            raise AppException(message="Requested shift not found or inactive.", status_code=404)

        # Prevent duplicate overlapping PENDING request for the same employee
        pending_rows = list(
            (
                await self.db.execute(
                    select(ShiftChangeRequest).where(
                        and_(
                            ShiftChangeRequest.company_id == company_id,
                            ShiftChangeRequest.employee_id == employee_id,
                            ShiftChangeRequest.status == "PENDING",
                        )
                    )
                )
            ).scalars().all()
        )
        for p in pending_rows:
            if _ranges_overlap(p.effective_date, p.end_date, effective_date, end_date):
                raise AppException(
                    message="Employee already has a pending shift change request covering overlapping dates.",
                    status_code=409,
                )

        current = await self._get_effective_assignment(employee_id, effective_date, company_id)
        current_shift_id = current.shift_id if current else emp.shift_id

        if current_shift_id == requested_shift_id and target_roster_entry_id is None:
            raise AppException(
                message="Employee is already assigned to the requested shift for that period.",
                status_code=400,
            )

        if target_roster_entry_id is not None:
            tr = (
                await self.db.execute(
                    select(ShiftPlanEntry).where(
                        ShiftPlanEntry.id == target_roster_entry_id,
                        ShiftPlanEntry.company_id == company_id,
                        ShiftPlanEntry.employee_id == employee_id,
                    )
                )
            ).scalars().first()
            if not tr:
                raise AppException(message="Target roster entry not found for employee.", status_code=404)
            if tr.shift_date != effective_date:
                raise AppException(message="Target roster date must match request effective_date.", status_code=409)

        req = ShiftChangeRequest(
            company_id=company_id,
            employee_id=employee_id,
            current_shift_id=current_shift_id,
            requested_shift_id=requested_shift_id,
            effective_date=effective_date,
            end_date=end_date,
            target_roster_entry_id=target_roster_entry_id,
            reason=reason.strip(),
            status="PENDING",
            request_id=get_current_request_id(),
            correlation_id=get_current_correlation_id(),
        )
        self.db.add(req)
        self.db.add(
            create_audit_entry(
                action="SHIFT_CHANGE_REQUESTED",
                company_id=company_id,
                user_id=actor_user_id or emp.user_id,
                entity_type="shift_change_request",
                entity_id=str(req.id),
                details=f"Employee {emp.id} requested '{shift.name}' effective {effective_date.isoformat()}",
            )
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=actor_user_id or emp.user_id,
            employee_id=emp.id,
            entity_type="shift_change_request",
            entity_id=str(req.id),
            action="SHIFT_CHANGE_REQUESTED",
            new_values={
                "requested_shift_id": str(requested_shift_id),
                "effective_date": effective_date.isoformat(),
                "end_date": end_date.isoformat() if end_date else None,
            },
            reason=reason.strip(),
        )
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            constraint_name = (
                getattr(exc.orig, "constraint_name", None)
                or getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            )
            if constraint_name in {
                "trg_shift_change_pending_range", "uq_shift_change_pending_emp_date"
            }:
                raise AppException(
                    message="Employee already has a pending shift change request covering overlapping dates.",
                    status_code=409,
                ) from exc
            raise
        await self.db.refresh(req)
        return req

    async def approve_change_request(
        self,
        request_id: uuid.UUID,
        company_id: uuid.UUID,
        reviewed_by: uuid.UUID,
        note: Optional[str] = None,
        *,
        reviewer_role: Optional[str] = None,
    ) -> ShiftChangeRequest:
        stmt = (
            select(ShiftChangeRequest)
            .where(and_(ShiftChangeRequest.id == request_id, ShiftChangeRequest.company_id == company_id))
            .with_for_update()
        )
        req = (await self.db.execute(stmt)).scalars().first()
        if not req:
            raise AppException(message="Change request not found.", status_code=404)
        if req.status != "PENDING":
            raise AppException(
                message=f"Change request is already {req.status} and cannot be approved.",
                status_code=409,
            )

        emp = (
            await self.db.execute(
                select(Employee)
                .where(
                    Employee.id == req.employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                )
                .with_for_update()
            )
        ).scalars().first()
        if not emp:
            raise AppException(message="Target employee not found.", status_code=404)

        # Security: block self-approval and enforce manager hierarchy scope
        if emp.user_id and emp.user_id == reviewed_by:
            raise AppException(message="You cannot approve your own shift change request.", status_code=403)
        if (reviewer_role or "").lower() == "manager":
            await self._assert_manager_owns_employee(company_id, reviewed_by, emp)

        req_shift = await self.get_shift(req.requested_shift_id, company_id)
        if not req_shift or not req_shift.is_active:
            raise AppException(message="Requested shift is no longer active.", status_code=409)

        await assert_attendance_period_editable(
            self.db,
            company_id,
            req.effective_date,
            action="approve shift change request",
        )

        # Validate eligibility and conflicts cleanly before approval (R07, R29)
        exit_map = await load_active_exit_map(self.db, company_id, [emp.id])
        elig_ok, elig_msg = evaluate_employee_eligibility(emp, req.effective_date, exit_record=exit_map.get(emp.id))
        if not elig_ok:
            raise AppException(message=elig_msg or "Employee ineligible for approved shift change.", status_code=422)

        # Case A: bounded date range [effective_date, end_date] -> temporary override preserving underlying permanent assignment (R06, R07)
        # Case B: open-ended change (end_date is None) -> standard permanent handover / assignment
        applied_assign_id: Optional[uuid.UUID] = None
        if req.end_date is not None:
            res_temp = await self.assign_shift(
                company_id=company_id,
                shift_id=req.requested_shift_id,
                employee_ids=[emp.id],
                effective_date=req.effective_date,
                effective_to=req.end_date,
                is_temporary=True,
                assigned_by=reviewed_by,
                reason=f"Approved change request {req.id}",
                notes=f"Approved change request {req.id}: {note or ''}".strip(),
                strict_conflicts=True,
                commit=False,
            )
            if res_temp["assignments"]:
                applied_assign_id = res_temp["assignments"][0].id
        else:
            res_perm = await self.assign_shift(
                company_id=company_id,
                shift_id=req.requested_shift_id,
                employee_ids=[emp.id],
                effective_date=req.effective_date,
                is_temporary=False,
                assigned_by=reviewed_by,
                reason=f"Approved change request {req.id}",
                notes=f"Approved change request {req.id}: {note or ''}".strip(),
                strict_conflicts=True,
                commit=False,
            )
            if res_perm["assignments"]:
                applied_assign_id = res_perm["assignments"][0].id

        if req.target_roster_entry_id is not None:
            target_row = (await self.db.execute(
                select(ShiftPlanEntry, ShiftPlan)
                .join(ShiftPlan, ShiftPlan.id == ShiftPlanEntry.plan_id)
                .where(
                    ShiftPlanEntry.id == req.target_roster_entry_id,
                    ShiftPlanEntry.company_id == company_id,
                    ShiftPlanEntry.employee_id == emp.id,
                    ShiftPlan.company_id == company_id,
                )
                .with_for_update()
            )).first()
            if target_row is None:
                raise AppException(message="Target roster entry no longer exists.", status_code=409)
            entry, plan = target_row
            if entry.shift_date != req.effective_date or entry.shift_id != req.current_shift_id:
                raise AppException(message="Target roster entry changed since request submission.", status_code=409)
            if plan.status != ShiftPlanStatus.DRAFT or entry.is_published_active:
                raise AppException(message="Published or locked roster requires an authorized amendment.", status_code=409)
            entry.shift_id = req.requested_shift_id
            entry.shift_version_id = (
                res_temp["assignments"][0].shift_version_id if req.end_date is not None
                else res_perm["assignments"][0].shift_version_id
            )
            entry.shift_code = req_shift.code
            entry.shift_name = req_shift.name
            entry.start_time = _to_time_obj(req_shift.start_time)
            entry.end_time = _to_time_obj(req_shift.end_time)
            entry.is_overnight = bool(req_shift.is_overnight)
            entry.break_duration_minutes = req_shift.break_duration_minutes
            entry.night_premium_percent = req_shift.night_premium_percent
            entry.updated_by = reviewed_by
            record_roster_audit(
                self.db, company_id=company_id, actor_id=reviewed_by,
                employee_id=emp.id, entity_type="shift_plan_entry",
                entity_id=str(entry.id), action="SHIFT_CHANGE_DRAFT_ROSTER_UPDATED",
                new_values={"shift_id": str(req.requested_shift_id)},
            )

        req.status = "APPROVED"
        req.reviewed_by = reviewed_by
        req.reviewed_at = datetime.now(timezone.utc)
        req.review_note = note
        req.applied_assignment_id = applied_assign_id
        req.version = int(getattr(req, "version", 1) or 1) + 1

        self.db.add(
            create_audit_entry(
                action="SHIFT_CHANGE_APPROVED",
                company_id=company_id,
                user_id=reviewed_by,
                entity_type="shift_change_request",
                entity_id=str(req.id),
                details=f"Approved shift change for employee {emp.id} -> '{req_shift.name}'",
            )
        )
        record_roster_audit(
            self.db,
            company_id=company_id,
            actor_id=reviewed_by,
            employee_id=emp.id,
            entity_type="shift_change_request",
            entity_id=str(req.id),
            action="SHIFT_CHANGE_APPROVED",
            new_values={"status": "APPROVED", "applied_assignment_id": str(applied_assign_id) if applied_assign_id else None},
            reason=note,
        )
        if emp.user_id:
            await enqueue_roster_notification(
                self.db,
                company_id=company_id,
                event_type="roster.shift_change.approved",
                dedupe_key=f"shift_chg_approved:{req.id}",
                recipient_user_ids=[emp.user_id],
                title="Shift Change Request Approved",
                body=f"Your request to move to '{req_shift.name}' effective {req.effective_date.isoformat()} has been approved.",
                link="/attendance/shifts/change-requests",
                category="approvals",
                entity_type="shift_change_request",
                entity_id=str(req.id),
                actor_id=reviewed_by,
            )
            try:
                from app.services import notification_service
                await notification_service.notify(
                    self.db,
                    company_id=company_id,
                    recipient_ids=[emp.user_id],
                    type="SHIFT_CHANGE_APPROVED",
                    category="attendance",
                    module="shifts",
                    title="Shift Change Request Approved",
                    body=(
                        f"Your request to move to '{req_shift.name}' effective "
                        f"{req.effective_date.isoformat()} has been approved."
                    ),
                    link="/attendance/shifts/change-requests",
                    actor_id=reviewed_by,
                )
            except Exception:
                pass

        await self.db.commit()
        await self.db.refresh(req)
        await self._invalidate_cache_safe(company_id)
        return req

    async def reject_change_request(
        self,
        request_id: uuid.UUID,
        company_id: uuid.UUID,
        reviewed_by: uuid.UUID,
        note: str,
        *,
        reviewer_role: Optional[str] = None,
    ) -> ShiftChangeRequest:
        stmt = (
            select(ShiftChangeRequest)
            .where(and_(ShiftChangeRequest.id == request_id, ShiftChangeRequest.company_id == company_id))
            .with_for_update()
        )
        req = (await self.db.execute(stmt)).scalars().first()
        if not req:
            raise AppException(message="Change request not found.", status_code=404)
        if req.status != "PENDING":
            raise AppException(
                message=f"Change request is already {req.status} and cannot be rejected.",
                status_code=409,
            )

        emp = (
            await self.db.execute(
                select(Employee).where(Employee.id == req.employee_id, Employee.company_id == company_id)
            )
        ).scalars().first()
        if emp and (reviewer_role or "").lower() == "manager":
            await self._assert_manager_owns_employee(company_id, reviewed_by, emp)

        req.status = "REJECTED"
        req.reviewed_by = reviewed_by
        req.reviewed_at = datetime.now(timezone.utc)
        req.review_note = note

        self.db.add(
            create_audit_entry(
                action="SHIFT_CHANGE_REJECTED",
                company_id=company_id,
                user_id=reviewed_by,
                entity_type="shift_change_request",
                entity_id=str(req.id),
                details=f"Rejected shift change request for employee {req.employee_id}: {note}",
            )
        )
        if emp and emp.user_id:
            try:
                from app.services import notification_service
                await notification_service.notify(
                    self.db,
                    company_id=company_id,
                    recipient_ids=[emp.user_id],
                    type="SHIFT_CHANGE_REJECTED",
                    category="attendance",
                    module="shifts",
                    title="Shift Change Request Rejected",
                    body=f"Your shift change request for {req.effective_date.isoformat()} was rejected: {note}",
                    link="/attendance/shifts/change-requests",
                    actor_id=reviewed_by,
                )
            except Exception:
                pass

        await self.db.commit()
        await self.db.refresh(req)
        return req

    async def cancel_change_request(
        self,
        request_id: uuid.UUID,
        employee_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
        *,
        cancelled_by: Optional[uuid.UUID] = None,
        reason: Optional[str] = None,
        withdraw: bool = False,
    ) -> ShiftChangeRequest:
        conds = [
            ShiftChangeRequest.id == request_id,
            ShiftChangeRequest.employee_id == employee_id,
        ]
        if company_id is not None:
            conds.append(ShiftChangeRequest.company_id == company_id)
        req = (await self.db.execute(select(ShiftChangeRequest).where(and_(*conds)).with_for_update())).scalars().first()
        if not req:
            raise AppException(message="Change request not found.", status_code=404)
        if req.status != "PENDING":
            raise AppException(
                message=f"Change request is already {req.status} and cannot be {'withdrawn' if withdraw else 'cancelled'}.",
                status_code=409,
            )

        req.status = "WITHDRAWN" if withdraw else "CANCELLED"
        req.cancelled_by = cancelled_by
        req.cancelled_at = datetime.now(timezone.utc)
        req.cancellation_reason = reason
        req.version = int(getattr(req, "version", 1) or 1) + 1
        record_roster_audit(
            self.db,
            company_id=req.company_id,
            actor_id=cancelled_by,
            employee_id=employee_id,
            entity_type="shift_change_request",
            entity_id=str(req.id),
            action=f"SHIFT_CHANGE_{req.status}",
            reason=reason,
        )
        await self.db.commit()
        await self.db.refresh(req)
        return req

    async def withdraw_change_request(
        self,
        request_id: uuid.UUID,
        employee_id: uuid.UUID,
        company_id: uuid.UUID,
        *,
        actor_user_id: Optional[uuid.UUID] = None,
        reason: Optional[str] = None,
    ) -> ShiftChangeRequest:
        return await self.cancel_change_request(
            request_id=request_id,
            employee_id=employee_id,
            company_id=company_id,
            cancelled_by=actor_user_id,
            reason=reason,
            withdraw=True,
        )

    async def list_change_requests(
        self,
        company_id: uuid.UUID,
        status: Optional[str] = None,
        page: int = 1,
        limit: int = 20,
        *,
        manager_user_id: Optional[uuid.UUID] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        stmt = (
            select(ShiftChangeRequest, Employee)
            .join(Employee, ShiftChangeRequest.employee_id == Employee.id)
            .where(ShiftChangeRequest.company_id == company_id, Employee.company_id == company_id)
        )
        if status:
            stmt = stmt.where(ShiftChangeRequest.status == status.upper())
        if manager_user_id is not None:
            allowed_ids = await get_authorized_manager_employee_ids(self.db, company_id, manager_user_id)
            if not allowed_ids:
                return [], 0
            stmt = stmt.where(Employee.id.in_(list(allowed_ids)))
        stmt = stmt.order_by(ShiftChangeRequest.created_at.desc())

        total = (await self.db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
        rows = (await self.db.execute(stmt.offset((page - 1) * limit).limit(limit))).all()

        reqs = [r for r, _ in rows]
        shift_ids = {r.requested_shift_id for r in reqs} | {r.current_shift_id for r in reqs if r.current_shift_id}
        shifts_map = (
            {
                s.id: s.name
                for s in (
                    await self.db.execute(
                        select(Shift).where(Shift.company_id == company_id, Shift.id.in_(shift_ids))
                    )
                ).scalars().all()
            }
            if shift_ids
            else {}
        )

        items = [
            {
                "id": str(r.id),
                "employee_id": str(r.employee_id),
                "employee_name": f"{emp.first_name} {emp.last_name}".strip(),
                "current_shift_id": str(r.current_shift_id) if r.current_shift_id else None,
                "current_shift_name": shifts_map.get(r.current_shift_id) if r.current_shift_id else emp.shift,
                "requested_shift_id": str(r.requested_shift_id),
                "requested_shift_name": shifts_map.get(r.requested_shift_id),
                "effective_date": r.effective_date.isoformat(),
                "end_date": r.end_date.isoformat() if r.end_date else None,
                "reason": r.reason,
                "status": r.status,
                "reviewed_by": str(r.reviewed_by) if r.reviewed_by else None,
                "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
                "review_note": r.review_note,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r, emp in rows
        ]
        return items, int(total)

    async def list_my_change_requests(
        self, employee_id: uuid.UUID, company_id: uuid.UUID, page: int = 1, limit: int = 20
    ) -> Tuple[List[Dict[str, Any]], int]:
        stmt = (
            select(ShiftChangeRequest)
            .where(
                and_(
                    ShiftChangeRequest.employee_id == employee_id,
                    ShiftChangeRequest.company_id == company_id,
                )
            )
            .order_by(ShiftChangeRequest.created_at.desc())
        )
        total = (await self.db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
        reqs = list((await self.db.execute(stmt.offset((page - 1) * limit).limit(limit))).scalars().all())
        shift_ids = {r.requested_shift_id for r in reqs} | {r.current_shift_id for r in reqs if r.current_shift_id}
        shifts_map = (
            {
                s.id: s.name
                for s in (
                    await self.db.execute(
                        select(Shift).where(Shift.company_id == company_id, Shift.id.in_(shift_ids))
                    )
                ).scalars().all()
            }
            if shift_ids
            else {}
        )
        items = [
            {
                "id": str(r.id),
                "employee_id": str(r.employee_id),
                "current_shift_id": str(r.current_shift_id) if r.current_shift_id else None,
                "current_shift_name": shifts_map.get(r.current_shift_id) if r.current_shift_id else None,
                "requested_shift_id": str(r.requested_shift_id),
                "requested_shift_name": shifts_map.get(r.requested_shift_id, "Shift"),
                "effective_date": r.effective_date.isoformat(),
                "start_date": r.effective_date.isoformat(),
                "end_date": r.end_date.isoformat() if r.end_date else None,
                "reason": r.reason,
                "status": r.status.lower(),
                "review_note": r.review_note,
                "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
                "created_at": r.created_at.isoformat() if r.created_at else r.effective_date.isoformat(),
            }
            for r in reqs
        ]
        return items, int(total)

    # ─────────────────────────────────────────────────────────────────────────
    # Internal Helpers
    # ─────────────────────────────────────────────────────────────────────────

    def _calculate_duration(self, start: time, end: time, is_overnight: bool) -> int:
        if is_overnight:
            return (24 - start.hour) * 60 - start.minute + end.hour * 60 + end.minute
        return (end.hour - start.hour) * 60 + (end.minute - start.minute)

    def _validate_timing_bounds(
        self, start: time, end: time, grace_period_minutes: int, break_duration_minutes: int
    ) -> Tuple[int, float, bool]:
        if start == end:
            raise AppException(message="start_time must be different from end_time.", status_code=400)
        is_overnight = end < start
        duration = self._calculate_duration(start, end, is_overnight)
        if duration < 60 or duration > 960:
            raise AppException(
                message="Shift duration must be between 60 minutes (1 hour) and 960 minutes (16 hours).",
                status_code=400,
            )
        if break_duration_minutes < 0 or break_duration_minutes >= duration:
            raise AppException(
                message="break_duration_minutes must be non-negative and less than shift duration.",
                status_code=400,
            )
        net_minutes = duration - break_duration_minutes
        if grace_period_minutes < 0 or grace_period_minutes > min(120, net_minutes):
            raise AppException(
                message="grace_period_minutes must be between 0 and min(120, net shift duration).",
                status_code=400,
            )
        work_hours = round(max(0, net_minutes) / 60.0, 2)
        return duration, work_hours, is_overnight

    async def _resolve_or_validate_code(
        self, company_id: uuid.UUID, name: str, code: Optional[str]
    ) -> str:
        if code and code.strip():
            norm = code.strip().upper()
            if not re.match(r"^[A-Z0-9_-]{2,20}$", norm):
                raise AppException(message="Shift code must match ^[A-Z0-9_-]{2,20}$.", status_code=400)
            return norm

        base = re.sub(r"[^A-Z0-9_-]+", "_", name.upper()).strip("_") or "SHIFT"
        base = base[:16]
        if len(base) < 2:
            base = f"SH_{base}"
        candidate = base[:20]
        counter = 1
        while True:
            existing = (
                await self.db.execute(
                    select(Shift.id).where(
                        Shift.company_id == company_id,
                        Shift.code == candidate,
                        Shift.deleted_at.is_(None),
                    )
                )
            ).scalars().first()
            if not existing:
                return candidate
            suffix = f"_{counter}"
            candidate = f"{base[: 20 - len(suffix)]}{suffix}"
            counter += 1

    async def _check_duplicate_shift(
        self, company_id: uuid.UUID, name: str, code: str, exclude_id: Optional[uuid.UUID] = None
    ) -> None:
        stmt = select(Shift).where(
            and_(
                Shift.company_id == company_id,
                Shift.deleted_at.is_(None),
                or_(
                    func.lower(Shift.name) == name.lower(),
                    Shift.code == code.upper(),
                ),
            )
        )
        if exclude_id:
            stmt = stmt.where(Shift.id != exclude_id)
        existing = (await self.db.execute(stmt)).scalars().first()
        if existing:
            if existing.name.lower() == name.lower():
                raise AppException(message="A shift with this name already exists.", status_code=409)
            raise AppException(message="A shift with this code already exists.", status_code=409)

    async def _unset_current_default(
        self,
        company_id: uuid.UUID,
        exclude_id: Optional[uuid.UUID] = None,
        *,
        department_id: Optional[uuid.UUID] = None,
        branch_id: Optional[uuid.UUID] = None,
    ) -> None:
        conds = [Shift.company_id == company_id, Shift.is_default.is_(True), Shift.deleted_at.is_(None)]
        if department_id is not None:
            conds.append(Shift.department_id == department_id)
        else:
            conds.append(Shift.department_id.is_(None))
        if branch_id is not None:
            conds.append(Shift.branch_id == branch_id)
        else:
            conds.append(Shift.branch_id.is_(None))
        stmt = select(Shift).where(and_(*conds))
        if exclude_id:
            stmt = stmt.where(Shift.id != exclude_id)
        rows = (await self.db.execute(stmt.with_for_update())).scalars().all()
        for current in rows:
            current.is_default = False
            current.updated_at = datetime.now(timezone.utc)
        if rows:
            await self.db.flush()

    async def _get_effective_assignment(
        self, employee_id: uuid.UUID, business_date: date, company_id: uuid.UUID
    ) -> Optional[EmployeeShiftAssignment]:
        stmt = (
            select(EmployeeShiftAssignment)
            .where(
                and_(
                    EmployeeShiftAssignment.employee_id == employee_id,
                    EmployeeShiftAssignment.company_id == company_id,
                    EmployeeShiftAssignment.effective_from <= business_date,
                    or_(
                        EmployeeShiftAssignment.effective_to.is_(None),
                        EmployeeShiftAssignment.effective_to >= business_date,
                    ),
                )
            )
            .order_by(EmployeeShiftAssignment.effective_from.desc())
        )
        return (await self.db.execute(stmt)).scalars().first()

    async def _assert_manager_owns_employee(
        self, company_id: uuid.UUID, manager_user_id: uuid.UUID, target_emp: Employee
    ) -> None:
        await assert_manager_team_scope(
            self.db,
            company_id,
            {"sub": str(manager_user_id), "role": RoleEnum.MANAGER.value},
            target_emp.id,
        )

    async def _invalidate_cache_safe(self, company_id: uuid.UUID) -> None:
        try:
            await invalidate_shifts_cache(company_id)
        except Exception:
            pass
