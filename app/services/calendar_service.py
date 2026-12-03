"""Calendar Management service layer: events, tenant-safe holidays, optional holiday approvals, meetings, imports."""

from __future__ import annotations

import calendar
import csv
import hashlib
import io
import json
import logging
import time as time_module
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal

from fastapi import Depends, HTTPException, UploadFile, status
from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.services.validation_service import assert_attendance_period_editable
from app.attendance.utils.timezone import company_today, get_company_tz
from app.core.cache_layer import invalidate_holidays_cache
from app.core.exceptions import (
    AppException,
    ConflictException,
    DatabaseException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from app.db.database import get_db_session
from app.models.audit_log import AuditLog, create_audit_entry
from app.models.calendar import EmployeeOptionalHolidaySelection, HolidayCalendar
from app.models.employee import Employee
from app.models.user import User
from app.repositories.calendar_repository import CalendarRepository
from app.repositories.employee_repository import EmployeeRepository
from app.schemas.calendar import (
    AnniversaryListItem,
    BirthdayListItem,
    CalendarDashboardView,
    CalendarEventCreate,
    CalendarEventResponse,
    CalendarEventUpdate,
    HolidayCreate,
    HolidayImportRequest,
    HolidayImportResult,
    HolidayImportRow,
    HolidayOptionalReviewRequest,
    HolidayOptionalSelectRequest,
    HolidayOptionalSelectionResponse,
    HolidayResponse,
    HolidayUpdate,
    MeetingCreate,
    MeetingResponse,
)

logger = logging.getLogger(__name__)

MAX_HOLIDAY_IMPORT_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_HOLIDAY_IMPORT_ROWS = 2000
_IMPORT_REPLAY_TTL_SECONDS = 30.0
_recent_import_submissions: dict[str, float] = {}


def project_holiday_date(holiday_date: date, target_year: int) -> date:
    """Project a recurring holiday onto `target_year`, safely handling Feb 29 on non-leap years."""
    if holiday_date.month == 2 and holiday_date.day == 29 and not calendar.isleap(target_year):
        return date(target_year, 2, 28)
    return date(target_year, holiday_date.month, holiday_date.day)


def _sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection characters when exporting CSV cells."""
    text_val = "" if value is None else str(value)
    if text_val and text_val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text_val
    return text_val


def _holiday_scope_signature(
    *,
    branch_id: uuid.UUID | None,
    branch: str | None,
    country: str | None,
    state: str | None,
    department: str | None,
) -> tuple[Any, ...]:
    return (
        branch_id,
        None if branch_id else (branch.strip().lower() if branch and branch.strip() else None),
        country.strip().lower() if country and country.strip() else None,
        state.strip().lower() if state and state.strip() else None,
        department.strip().lower() if department and department.strip() else None,
    )


def _is_holiday_applicable_to_employee(h: HolidayCalendar, emp: Employee) -> bool:
    """Evaluate strict holiday applicability against an employee's branch, department, and state."""
    if h.is_archived:
        return False

    emp_branch_id = getattr(emp, "branch_id", None)
    emp_branch_name = (getattr(emp, "branch", None) or "").strip().lower() or None
    emp_has_branch = bool(emp_branch_id or emp_branch_name)

    if h.branch_id is not None or (h.branch and h.branch.strip()):
        if not emp_has_branch:
            return False
        branch_id_match = h.branch_id is not None and emp_branch_id is not None and h.branch_id == emp_branch_id
        branch_name_match = (
            h.branch is not None
            and emp_branch_name is not None
            and h.branch.strip().lower() == emp_branch_name
        )
        if not (branch_id_match or branch_name_match):
            return False

    if h.department and h.department.strip():
        emp_dept = (getattr(emp, "department", None) or "").strip().lower()
        if not emp_dept or emp_dept != h.department.strip().lower():
            return False

    if h.state and h.state.strip():
        emp_state = (getattr(emp, "state_code", None) or "").strip().lower()
        if not emp_state or emp_state != h.state.strip().lower():
            return False

    return True


def _to_holiday_response(
    h: HolidayCalendar,
    *,
    projected_date: date | None = None,
    selection_status: str | None = None,
) -> HolidayResponse:
    return HolidayResponse(
        id=h.id,
        company_id=h.company_id,
        holiday_name=h.holiday_name,
        holiday_date=h.holiday_date,
        holiday_type=h.holiday_type,
        branch_id=h.branch_id,
        branch=h.branch,
        country=h.country,
        state=h.state,
        department=h.department,
        description=h.description,
        is_recurring=bool(h.is_recurring),
        is_optional=bool(h.is_optional),
        is_archived=bool(h.is_archived),
        archived_at=h.archived_at,
        archived_by=h.archived_by,
        created_by=h.created_by,
        created_at=h.created_at,
        updated_at=h.updated_at,
        projected_date=projected_date or h.holiday_date,
        selection_status=selection_status,
    )


def _prune_import_replay_cache(now_ts: float) -> None:
    expired = [k for k, exp in _recent_import_submissions.items() if exp <= now_ts]
    for k in expired:
        _recent_import_submissions.pop(k, None)


class CalendarService:
    def __init__(
        self,
        *,
        session: AsyncSession,
        repo: CalendarRepository,
        employee_repo: EmployeeRepository,
    ) -> None:
        self.session = session
        self.repo = repo
        self.employee_repo = employee_repo

    # ------------------------------------------------------------------
    # CalendarEvent Operations (tenant isolated)
    # ------------------------------------------------------------------

    async def create_event(
        self, company_id: uuid.UUID, user_id: uuid.UUID, payload: CalendarEventCreate
    ) -> CalendarEventResponse:
        logger.info("create_event | company_id=%s | title=%s | type=%s", company_id, payload.title, payload.event_type)
        try:
            event_kwargs = payload.model_dump(exclude={"reminder_minutes"})
            event_kwargs["created_by"] = user_id
            event_kwargs["status"] = payload.status.upper()
            event_kwargs["visibility"] = payload.visibility.upper()

            event = await self.repo.create_event(company_id, **event_kwargs)
            for mins in payload.reminder_minutes:
                await self.repo.add_reminder(event_id=event.id, reminder_minutes_before=mins)

            await self.session.commit()
            full_event = await self.repo.get_event_by_id(event.id, company_id)
            return CalendarEventResponse.model_validate(full_event)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_event: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def list_events(
        self,
        company_id: uuid.UUID,
        event_type: str | None = None,
        department: str | None = None,
        branch: str | None = None,
        status: str | None = None,
        visibility: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[CalendarEventResponse]:
        try:
            events = await self.repo.list_events(
                company_id,
                event_type=event_type,
                department=department,
                branch=branch,
                status=status,
                visibility=visibility,
                start_date=start_date,
                end_date=end_date,
                search=search,
                limit=limit,
                offset=offset,
            )
            return [CalendarEventResponse.model_validate(e) for e in events]
        except SQLAlchemyError as exc:
            logger.exception("list_events: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_event(self, company_id: uuid.UUID, event_uuid: uuid.UUID) -> CalendarEventResponse:
        try:
            event = await self.repo.get_event_by_id(event_uuid, company_id)
            if not event:
                raise NotFoundException(message="Calendar event not found.")
            return CalendarEventResponse.model_validate(event)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_event: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_event(
        self, company_id: uuid.UUID, event_uuid: uuid.UUID, payload: CalendarEventUpdate
    ) -> CalendarEventResponse:
        logger.info("update_event | company_id=%s | event_id=%s", company_id, event_uuid)
        try:
            event = await self.repo.get_event_by_id(event_uuid, company_id)
            if not event:
                raise NotFoundException(message="Calendar event not found.")

            update_data = {k: v for k, v in payload.model_dump(exclude_unset=True).items()}
            if update_data.get("status"):
                update_data["status"] = update_data["status"].upper()
            if update_data.get("visibility"):
                update_data["visibility"] = update_data["visibility"].upper()

            new_start = update_data.get("start_date", event.start_date)
            new_end = update_data.get("end_date", event.end_date)
            if new_end < new_start:
                raise ValidationException(message="end_date cannot be before start_date.")

            if update_data:
                await self.repo.update_event(event_uuid, company_id, **update_data)
            await self.session.commit()

            full_event = await self.repo.get_event_by_id(event_uuid, company_id)
            return CalendarEventResponse.model_validate(full_event)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_event: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def delete_event(self, company_id: uuid.UUID, event_uuid: uuid.UUID) -> None:
        logger.info("delete_event | company_id=%s | event_id=%s", company_id, event_uuid)
        try:
            event = await self.repo.get_event_by_id(event_uuid, company_id)
            if not event:
                raise NotFoundException(message="Calendar event not found.")
            await self.repo.soft_delete_event(event_uuid, company_id)
            await self.session.commit()
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("delete_event: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Holiday Calendar Operations (tenant isolated + scoped + locked)
    # ------------------------------------------------------------------

    async def create_holiday(
        self,
        company_id: uuid.UUID,
        payload: HolidayCreate,
        *,
        actor_id: uuid.UUID | None = None,
        actor_role: str | None = None,
    ) -> HolidayResponse:
        logger.info("create_holiday | company_id=%s | name=%s | date=%s", company_id, payload.holiday_name, payload.holiday_date)
        try:
            await assert_attendance_period_editable(
                self.session,
                company_id,
                payload.holiday_date,
                action="create holiday in a locked payroll period",
                allow_retroactive=False,
                actor_role=actor_role,
            )

            resolved_branch_id, resolved_branch, branch_err = await self.repo.resolve_company_branch(
                company_id, branch_id=payload.branch_id, branch_name=payload.branch
            )
            if branch_err:
                raise ValidationException(message=branch_err, field="branch")

            conflict = await self.repo.find_scope_conflict(
                company_id,
                holiday_date=payload.holiday_date,
                branch_id=resolved_branch_id,
                branch=resolved_branch,
                country=payload.country,
                state=payload.state,
                department=payload.department,
            )
            if conflict is not None:
                raise ConflictException(
                    message=f"A holiday ('{conflict.holiday_name}') already exists for {payload.holiday_date} with the same scope.",
                    code="HOLIDAY_DUPLICATE",
                )

            holiday = await self.repo.create_holiday(
                company_id,
                holiday_name=payload.holiday_name,
                holiday_date=payload.holiday_date,
                holiday_type=payload.holiday_type,
                branch_id=resolved_branch_id,
                branch=resolved_branch,
                country=payload.country,
                state=payload.state,
                department=payload.department,
                description=payload.description,
                is_recurring=payload.is_recurring,
                is_optional=bool(payload.is_optional),
                created_by=actor_id,
            )

            self.session.add(
                create_audit_entry(
                    action="holiday.create",
                    company_id=company_id,
                    user_id=actor_id,
                    entity_type="holiday",
                    entity_id=str(holiday.id),
                    details=f"Created holiday '{holiday.holiday_name}' on {holiday.holiday_date}",
                    metadata_json=json.dumps(
                        {
                            "holiday_date": holiday.holiday_date.isoformat(),
                            "holiday_type": holiday.holiday_type,
                            "branch": holiday.branch,
                            "branch_id": str(holiday.branch_id) if holiday.branch_id else None,
                            "country": holiday.country,
                            "state": holiday.state,
                            "department": holiday.department,
                            "is_optional": holiday.is_optional,
                        }
                    ),
                )
            )
            await self.session.commit()
            await self.session.refresh(holiday)
            await invalidate_holidays_cache(str(company_id))
            return _to_holiday_response(holiday)
        except AppException:
            await self.session.rollback()
            raise
        except HTTPException:
            await self.session.rollback()
            raise
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictException(
                message="A duplicate holiday already exists for this date and scope.",
                code="HOLIDAY_DUPLICATE",
            ) from exc
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_holiday: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_holiday(self, company_id: uuid.UUID, holiday_uuid: uuid.UUID) -> HolidayResponse:
        try:
            holiday = await self.repo.get_holiday_by_id(holiday_uuid, company_id)
            if not holiday:
                raise NotFoundException(message="Holiday not found.")
            return _to_holiday_response(holiday)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_holiday: db error", exc_info=exc)
            raise DatabaseException() from exc

    def _project_holidays_list(
        self, holidays: list[HolidayCalendar], *, year: int | None
    ) -> list[HolidayResponse]:
        if year is None:
            return [_to_holiday_response(h) for h in holidays]

        # Project recurring holidays safely (e.g., Feb 29 -> Feb 28 in non-leap year)
        # without duplicating when an explicit non-recurring entry overrides that same date & scope.
        explicit_keys: set[tuple[date, tuple[Any, ...]]] = set()
        for h in holidays:
            if h.holiday_date.year == year:
                explicit_keys.add(
                    (
                        h.holiday_date,
                        _holiday_scope_signature(
                            branch_id=h.branch_id,
                            branch=h.branch,
                            country=h.country,
                            state=h.state,
                            department=h.department,
                        ),
                    )
                )

        projected_items: list[HolidayResponse] = []
        seen_recurring: set[tuple[date, tuple[Any, ...]]] = set()
        for h in holidays:
            eff_date = h.holiday_date if h.holiday_date.year == year else project_holiday_date(h.holiday_date, year)
            sig = _holiday_scope_signature(
                branch_id=h.branch_id,
                branch=h.branch,
                country=h.country,
                state=h.state,
                department=h.department,
            )
            if h.holiday_date.year != year:
                if (eff_date, sig) in explicit_keys or (eff_date, sig) in seen_recurring:
                    continue
                seen_recurring.add((eff_date, sig))
            projected_items.append(_to_holiday_response(h, projected_date=eff_date))

        projected_items.sort(key=lambda item: (item.projected_date or item.holiday_date, item.holiday_name.lower()))
        return projected_items

    async def list_holidays(
        self,
        company_id: uuid.UUID,
        *,
        branch: str | None = None,
        branch_id: uuid.UUID | None = None,
        country: str | None = None,
        state: str | None = None,
        department: str | None = None,
        year: int | None = None,
        include_archived: bool = False,
        include_optional: bool = True,
        company_wide_only: bool = False,
    ) -> list[HolidayResponse]:
        try:
            holidays = await self.repo.list_holidays(
                company_id,
                branch=branch,
                branch_id=branch_id,
                country=country,
                state=state,
                department=department,
                year=year,
                include_archived=include_archived,
                include_optional=include_optional,
                company_wide_only=company_wide_only,
            )
            return self._project_holidays_list(holidays, year=year)
        except SQLAlchemyError as exc:
            logger.exception("list_holidays: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def list_employee_holidays(
        self,
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        year: int | None = None,
    ) -> list[HolidayResponse]:
        """List holidays strictly applicable to the signed-in employee."""
        emp = (
            await self.session.execute(
                select(Employee).where(
                    and_(
                        Employee.user_id == user_id,
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,  # noqa: E712
                    )
                )
            )
        ).scalar_one_or_none()

        if emp is None:
            return await self.list_holidays(company_id, year=year, company_wide_only=True)

        emp_branch_id = getattr(emp, "branch_id", None)
        emp_branch = (getattr(emp, "branch", None) or "").strip() or None
        company_wide_only = not (emp_branch_id or emp_branch)

        raw_holidays = await self.repo.list_holidays(
            company_id,
            branch=emp_branch,
            branch_id=emp_branch_id,
            year=year,
            include_archived=False,
            include_optional=True,
            company_wide_only=company_wide_only,
        )
        applicable = [h for h in raw_holidays if _is_holiday_applicable_to_employee(h, emp)]
        projected = self._project_holidays_list(applicable, year=year)

        selections = await self.repo.list_optional_selections(company_id, employee_id=emp.id, year=year)
        sel_map = {s.holiday_id: s.status for s in selections}
        for item in projected:
            item.selection_status = sel_map.get(item.id)
        return projected

    async def update_holiday(
        self,
        company_id: uuid.UUID,
        holiday_uuid: uuid.UUID,
        payload: HolidayUpdate,
        *,
        actor_id: uuid.UUID | None = None,
        actor_role: str | None = None,
    ) -> HolidayResponse:
        try:
            holiday = await self.repo.get_holiday_by_id(holiday_uuid, company_id, for_update=True)
            if not holiday:
                raise NotFoundException(message="Holiday not found.")
            if holiday.is_archived:
                raise ConflictException(
                    message="Archived holidays cannot be modified directly. Restore the holiday first.",
                    code="HOLIDAY_ARCHIVED",
                )

            await assert_attendance_period_editable(
                self.session,
                company_id,
                holiday.holiday_date,
                action="modify holiday in a locked payroll period",
                allow_retroactive=False,
                actor_role=actor_role,
            )

            fields_set = payload.model_fields_set
            new_date = payload.holiday_date if "holiday_date" in fields_set and payload.holiday_date is not None else holiday.holiday_date
            if new_date != holiday.holiday_date:
                await assert_attendance_period_editable(
                    self.session,
                    company_id,
                    new_date,
                    action="move holiday into a locked payroll period",
                    allow_retroactive=False,
                    actor_role=actor_role,
                )

            new_name = payload.holiday_name if "holiday_name" in fields_set and payload.holiday_name is not None else holiday.holiday_name
            new_type = payload.holiday_type if "holiday_type" in fields_set and payload.holiday_type is not None else holiday.holiday_type

            if "is_optional" in fields_set and payload.is_optional is not None:
                new_is_optional = bool(payload.is_optional)
                if new_is_optional is False and new_type in {"OPTIONAL", "RESTRICTED", "FLOATING"}:
                    raise ValidationException(message="OPTIONAL/RESTRICTED/FLOATING holiday must keep is_optional=true.")
            else:
                new_is_optional = True if new_type in {"OPTIONAL", "RESTRICTED", "FLOATING"} else holiday.is_optional

            branch_id_input = payload.branch_id if "branch_id" in fields_set else holiday.branch_id
            branch_input = payload.branch if "branch" in fields_set else (
                None if ("branch_id" in fields_set and payload.branch_id != holiday.branch_id) else holiday.branch
            )
            if "branch_id" in fields_set and payload.branch_id is None and "branch" not in fields_set:
                branch_input = None

            resolved_branch_id, resolved_branch, branch_err = await self.repo.resolve_company_branch(
                company_id, branch_id=branch_id_input, branch_name=branch_input
            )
            if branch_err:
                raise ValidationException(message=branch_err, field="branch")

            new_country = payload.country if "country" in fields_set else holiday.country
            new_state = payload.state if "state" in fields_set else holiday.state
            new_department = payload.department if "department" in fields_set else holiday.department
            new_description = payload.description if "description" in fields_set else holiday.description
            new_is_recurring = (
                bool(payload.is_recurring)
                if "is_recurring" in fields_set and payload.is_recurring is not None
                else holiday.is_recurring
            )

            conflict = await self.repo.find_scope_conflict(
                company_id,
                holiday_date=new_date,
                branch_id=resolved_branch_id,
                branch=resolved_branch,
                country=new_country,
                state=new_state,
                department=new_department,
                exclude_id=holiday_uuid,
            )
            if conflict is not None:
                raise ConflictException(
                    message=f"Holiday '{conflict.holiday_name}' already exists for {new_date} with the same scope.",
                    code="HOLIDAY_DUPLICATE",
                )

            holiday.holiday_name = new_name
            holiday.holiday_date = new_date
            holiday.holiday_type = new_type
            holiday.branch_id = resolved_branch_id
            holiday.branch = resolved_branch
            holiday.country = new_country
            holiday.state = new_state
            holiday.department = new_department
            holiday.description = new_description
            holiday.is_recurring = new_is_recurring
            holiday.is_optional = new_is_optional
            holiday.updated_at = datetime.now(timezone.utc)

            self.session.add(
                create_audit_entry(
                    action="holiday.update",
                    company_id=company_id,
                    user_id=actor_id,
                    entity_type="holiday",
                    entity_id=str(holiday.id),
                    details=f"Updated holiday '{holiday.holiday_name}' ({holiday.holiday_date})",
                )
            )
            await self.session.commit()
            await self.session.refresh(holiday)
            await invalidate_holidays_cache(str(company_id))
            return _to_holiday_response(holiday)
        except AppException:
            await self.session.rollback()
            raise
        except HTTPException:
            await self.session.rollback()
            raise
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictException(message="Duplicate holiday for this date and scope.", code="HOLIDAY_DUPLICATE") from exc
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_holiday: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def archive_holiday(
        self,
        company_id: uuid.UUID,
        holiday_uuid: uuid.UUID,
        *,
        actor_id: uuid.UUID | None = None,
        actor_role: str | None = None,
    ) -> HolidayResponse:
        try:
            holiday = await self.repo.get_holiday_by_id(holiday_uuid, company_id, for_update=True)
            if not holiday:
                raise NotFoundException(message="Holiday not found.")
            if holiday.is_archived:
                return _to_holiday_response(holiday)

            await assert_attendance_period_editable(
                self.session,
                company_id,
                holiday.holiday_date,
                action="archive holiday in a locked payroll period",
                allow_retroactive=False,
                actor_role=actor_role,
            )

            holiday.is_archived = True
            holiday.archived_at = datetime.now(timezone.utc)
            holiday.archived_by = actor_id
            holiday.updated_at = datetime.now(timezone.utc)

            self.session.add(
                create_audit_entry(
                    action="holiday.archive",
                    company_id=company_id,
                    user_id=actor_id,
                    entity_type="holiday",
                    entity_id=str(holiday.id),
                    details=f"Archived holiday '{holiday.holiday_name}' ({holiday.holiday_date})",
                )
            )
            await self.session.commit()
            await self.session.refresh(holiday)
            await invalidate_holidays_cache(str(company_id))
            return _to_holiday_response(holiday)
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("archive_holiday: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def restore_holiday(
        self,
        company_id: uuid.UUID,
        holiday_uuid: uuid.UUID,
        *,
        actor_id: uuid.UUID | None = None,
        actor_role: str | None = None,
    ) -> HolidayResponse:
        try:
            holiday = await self.repo.get_holiday_by_id(holiday_uuid, company_id, for_update=True)
            if not holiday:
                raise NotFoundException(message="Holiday not found.")
            if not holiday.is_archived:
                return _to_holiday_response(holiday)

            await assert_attendance_period_editable(
                self.session,
                company_id,
                holiday.holiday_date,
                action="restore holiday in a locked payroll period",
                allow_retroactive=False,
                actor_role=actor_role,
            )

            conflict = await self.repo.find_scope_conflict(
                company_id,
                holiday_date=holiday.holiday_date,
                branch_id=holiday.branch_id,
                branch=holiday.branch,
                country=holiday.country,
                state=holiday.state,
                department=holiday.department,
                exclude_id=holiday.id,
            )
            if conflict is not None:
                raise ConflictException(
                    message=f"Cannot restore holiday: active holiday '{conflict.holiday_name}' already occupies {holiday.holiday_date} for this scope.",
                    code="HOLIDAY_RESTORE_CONFLICT",
                )

            holiday.is_archived = False
            holiday.archived_at = None
            holiday.archived_by = None
            holiday.updated_at = datetime.now(timezone.utc)

            self.session.add(
                create_audit_entry(
                    action="holiday.restore",
                    company_id=company_id,
                    user_id=actor_id,
                    entity_type="holiday",
                    entity_id=str(holiday.id),
                    details=f"Restored holiday '{holiday.holiday_name}' ({holiday.holiday_date})",
                )
            )
            await self.session.commit()
            await self.session.refresh(holiday)
            await invalidate_holidays_cache(str(company_id))
            return _to_holiday_response(holiday)
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictException(message="Duplicate active holiday prevents restore.", code="HOLIDAY_RESTORE_CONFLICT") from exc
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("restore_holiday: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def delete_holiday(
        self,
        company_id: uuid.UUID,
        holiday_uuid: uuid.UUID,
        *,
        actor_id: uuid.UUID | None = None,
        actor_role: str | None = None,
    ) -> dict[str, Any]:
        try:
            holiday = await self.repo.get_holiday_by_id(holiday_uuid, company_id, for_update=True)
            if not holiday:
                raise NotFoundException(message="Holiday not found.")

            await assert_attendance_period_editable(
                self.session,
                company_id,
                holiday.holiday_date,
                action="delete holiday in a locked payroll period",
                allow_retroactive=False,
                actor_role=actor_role,
            )

            # Preserve historical optional holiday selection records via archive instead of cascade delete
            has_selections = (
                await self.session.execute(
                    select(EmployeeOptionalHolidaySelection.id)
                    .where(
                        and_(
                            EmployeeOptionalHolidaySelection.company_id == company_id,
                            EmployeeOptionalHolidaySelection.holiday_id == holiday_uuid,
                            EmployeeOptionalHolidaySelection.status == "APPROVED",
                        )
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()

            if has_selections is not None:
                holiday.is_archived = True
                holiday.archived_at = datetime.now(timezone.utc)
                holiday.archived_by = actor_id
                holiday.updated_at = datetime.now(timezone.utc)
                self.session.add(
                    create_audit_entry(
                        action="holiday.archive_on_delete",
                        company_id=company_id,
                        user_id=actor_id,
                        entity_type="holiday",
                        entity_id=str(holiday.id),
                        details=f"Archived holiday '{holiday.holiday_name}' ({holiday.holiday_date}) to preserve approved optional selections",
                    )
                )
                await self.session.commit()
                await invalidate_holidays_cache(str(company_id))
                return {"archived": True, "deleted": False}

            self.session.add(
                create_audit_entry(
                    action="holiday.delete",
                    company_id=company_id,
                    user_id=actor_id,
                    entity_type="holiday",
                    entity_id=str(holiday.id),
                    details=f"Deleted holiday '{holiday.holiday_name}' ({holiday.holiday_date})",
                )
            )
            await self.repo.delete_holiday(holiday_uuid, company_id)
            await self.session.commit()
            await invalidate_holidays_cache(str(company_id))
            return {"archived": False, "deleted": True}
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("delete_holiday: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Optional Holiday Selection & Approval Workflow
    # ------------------------------------------------------------------

    async def select_optional_holiday(
        self,
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        holiday_id: uuid.UUID,
        payload: HolidayOptionalSelectRequest | None = None,
    ) -> HolidayOptionalSelectionResponse:
        try:
            emp = (
                await self.session.execute(
                    select(Employee).where(
                        and_(
                            Employee.user_id == user_id,
                            Employee.company_id == company_id,
                            Employee.is_deleted == False,  # noqa: E712
                        )
                    )
                )
            ).scalar_one_or_none()
            if emp is None:
                raise NotFoundException(message="Employee profile not found for caller.")

            holiday = await self.repo.get_holiday_by_id(holiday_id, company_id)
            if holiday is None or holiday.is_archived:
                raise NotFoundException(message="Optional holiday not found.")
            if not holiday.is_optional:
                raise ValidationException(message="Only optional holidays can be selected by employees.")
            if not _is_holiday_applicable_to_employee(holiday, emp):
                raise ForbiddenException(message="This optional holiday is not applicable to your branch or department.")

            await assert_attendance_period_editable(
                self.session,
                company_id,
                holiday.holiday_date,
                action="select optional holiday in a locked payroll period",
            )

            existing = await self.repo.get_employee_optional_selection(
                company_id, emp.id, holiday.id, for_update=True
            )
            reason = payload.reason if payload else None
            if existing is not None:
                if existing.status == "APPROVED":
                    raise ConflictException(message="You already have an approved selection for this optional holiday.")
                if existing.status == "PENDING":
                    raise ConflictException(message="You already have a pending selection for this optional holiday.")
                existing.status = "PENDING"
                existing.reason = reason
                existing.selected_by = user_id
                existing.reviewed_by = None
                existing.reviewed_at = None
                existing.review_note = None
                selection = existing
            else:
                selection = await self.repo.create_optional_selection(
                    company_id,
                    employee_id=emp.id,
                    holiday_id=holiday.id,
                    holiday_year=holiday.holiday_date.year,
                    status="PENDING",
                    reason=reason,
                    selected_by=user_id,
                )

            self.session.add(
                create_audit_entry(
                    action="optional_holiday.select",
                    company_id=company_id,
                    user_id=user_id,
                    entity_type="optional_holiday_selection",
                    entity_id=str(selection.id),
                    details=f"Employee selected optional holiday '{holiday.holiday_name}' ({holiday.holiday_date})",
                )
            )
            await self.session.commit()
            await self.session.refresh(selection)

            return HolidayOptionalSelectionResponse(
                id=selection.id,
                company_id=selection.company_id,
                employee_id=selection.employee_id,
                employee_name=f"{emp.first_name} {emp.last_name}".strip(),
                holiday_id=selection.holiday_id,
                holiday_name=holiday.holiday_name,
                holiday_date=holiday.holiday_date,
                holiday_year=selection.holiday_year,
                status=selection.status,
                reason=selection.reason,
                selected_by=selection.selected_by,
                reviewed_by=selection.reviewed_by,
                reviewed_at=selection.reviewed_at,
                review_note=selection.review_note,
                created_at=selection.created_at,
                updated_at=selection.updated_at,
            )
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("select_optional_holiday: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def review_optional_holiday(
        self,
        company_id: uuid.UUID,
        selection_id: uuid.UUID,
        reviewer_user_id: uuid.UUID,
        reviewer_role: str,
        payload: HolidayOptionalReviewRequest,
    ) -> HolidayOptionalSelectionResponse:
        try:
            selection = await self.repo.get_optional_selection_by_id(selection_id, company_id, for_update=True)
            if selection is None:
                raise NotFoundException(message="Optional holiday selection not found.")

            emp = await self.session.get(Employee, selection.employee_id)
            if emp is None or emp.company_id != company_id:
                raise NotFoundException(message="Optional holiday selection not found.")
            if emp.user_id == reviewer_user_id:
                raise ForbiddenException(message="You cannot approve or reject your own optional holiday request.")

            if reviewer_role.lower() == "manager":
                mgr_emp = await self.employee_repo.get_by_user_id(reviewer_user_id)
                if mgr_emp is None or (
                    emp.reporting_manager_id != mgr_emp.id and emp.manager_id != mgr_emp.id
                ):
                    raise ForbiddenException(
                        message="Managers can only review optional holiday requests for direct reports."
                    )

            if selection.status != "PENDING":
                raise ConflictException(message=f"Selection is already {selection.status} and cannot be reviewed again.")

            holiday = await self.repo.get_holiday_by_id(selection.holiday_id, company_id)
            if holiday is None:
                raise NotFoundException(message="Holiday associated with this selection was not found.")

            await assert_attendance_period_editable(
                self.session,
                company_id,
                holiday.holiday_date,
                action="review optional holiday in a locked payroll period",
                allow_retroactive=False,
                actor_role=reviewer_role,
            )

            selection.status = payload.status
            selection.reviewed_by = reviewer_user_id
            selection.reviewed_at = datetime.now(timezone.utc)
            selection.review_note = payload.review_note

            self.session.add(
                create_audit_entry(
                    action=f"optional_holiday.{payload.status.lower()}",
                    company_id=company_id,
                    user_id=reviewer_user_id,
                    entity_type="optional_holiday_selection",
                    entity_id=str(selection.id),
                    details=f"{payload.status} optional holiday '{holiday.holiday_name}' for employee {emp.id}",
                )
            )

            if emp.user_id:
                from app.services import notification_service

                await notification_service.notify(
                    self.session,
                    company_id=company_id,
                    recipient_ids=[emp.user_id],
                    type=f"holiday.optional.{payload.status.lower()}",
                    category="calendar",
                    module="holidays",
                    title=f"Optional Holiday {payload.status.title()}: {holiday.holiday_name}",
                    body=f"Your optional holiday selection for {holiday.holiday_date.isoformat()} was {payload.status.lower()}.",
                    link="/dashboard/calendar",
                    entity={"type": "optional_holiday_selection", "id": str(selection.id)},
                    actor_id=reviewer_user_id,
                    dedupe_key=f"opt-holiday:{selection.id}:{payload.status.lower()}",
                )

            await self.session.commit()
            await self.session.refresh(selection)
            await invalidate_holidays_cache(str(company_id))

            return HolidayOptionalSelectionResponse(
                id=selection.id,
                company_id=selection.company_id,
                employee_id=selection.employee_id,
                employee_name=f"{emp.first_name} {emp.last_name}".strip(),
                holiday_id=selection.holiday_id,
                holiday_name=holiday.holiday_name,
                holiday_date=holiday.holiday_date,
                holiday_year=selection.holiday_year,
                status=selection.status,
                reason=selection.reason,
                selected_by=selection.selected_by,
                reviewed_by=selection.reviewed_by,
                reviewed_at=selection.reviewed_at,
                review_note=selection.review_note,
                created_at=selection.created_at,
                updated_at=selection.updated_at,
            )
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("review_optional_holiday: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def list_optional_selections(
        self,
        company_id: uuid.UUID,
        *,
        status_filter: str | None = None,
        year: int | None = None,
        employee_id: uuid.UUID | None = None,
    ) -> list[HolidayOptionalSelectionResponse]:
        rows = await self.repo.list_optional_selections(
            company_id, employee_id=employee_id, status_filter=status_filter, year=year
        )
        if not rows:
            return []
        emp_ids = {r.employee_id for r in rows}
        hol_ids = {r.holiday_id for r in rows}
        emps = {
            e.id: f"{e.first_name} {e.last_name}".strip()
            for e in (await self.session.execute(select(Employee).where(Employee.id.in_(emp_ids)))).scalars().all()
        }
        hols = {
            h.id: h
            for h in (
                await self.session.execute(
                    select(HolidayCalendar).where(
                        and_(HolidayCalendar.company_id == company_id, HolidayCalendar.id.in_(hol_ids))
                    )
                )
            ).scalars().all()
        }
        return [
            HolidayOptionalSelectionResponse(
                id=r.id,
                company_id=r.company_id,
                employee_id=r.employee_id,
                employee_name=emps.get(r.employee_id),
                holiday_id=r.holiday_id,
                holiday_name=hols[r.holiday_id].holiday_name if r.holiday_id in hols else None,
                holiday_date=hols[r.holiday_id].holiday_date if r.holiday_id in hols else None,
                holiday_year=r.holiday_year,
                status=r.status,
                reason=r.reason,
                selected_by=r.selected_by,
                reviewed_by=r.reviewed_by,
                reviewed_at=r.reviewed_at,
                review_note=r.review_note,
                created_at=r.created_at,
                updated_at=r.updated_at,
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Transactional Bulk Import (JSON + CSV/XLSX) & Safe CSV Export
    # ------------------------------------------------------------------

    def _register_import_submission(self, company_id: uuid.UUID, signature_key: str) -> None:
        now_ts = time_module.time()
        _prune_import_replay_cache(now_ts)
        full_key = f"{company_id}:{signature_key}"
        if full_key in _recent_import_submissions:
            raise ConflictException(
                message="Duplicate holiday import submission detected. Please wait before resubmitting the identical payload.",
                code="DUPLICATE_IMPORT_SUBMISSION",
            )
        _recent_import_submissions[full_key] = now_ts + _IMPORT_REPLAY_TTL_SECONDS

    def _release_import_submission(self, company_id: uuid.UUID, signature_key: str) -> None:
        _recent_import_submissions.pop(f"{company_id}:{signature_key}", None)

    async def import_holidays(
        self,
        company_id: uuid.UUID,
        payload: HolidayImportRequest,
        *,
        actor_id: uuid.UUID | None = None,
        actor_role: str | None = None,
        header_idempotency_key: str | None = None,
    ) -> HolidayImportResult:
        idem_key = (header_idempotency_key or payload.idempotency_key or "").strip()
        if not idem_key:
            digest = hashlib.sha256(payload.model_dump_json().encode("utf-8")).hexdigest()
            idem_key = f"hash:{digest}"
        else:
            idem_key = f"key:{idem_key}"

        self._register_import_submission(company_id, idem_key)

        created = 0
        updated = 0
        skipped = 0
        failed = 0
        errors: list[dict[str, Any]] = []
        seen_batch_keys: set[tuple[date, tuple[Any, ...]]] = set()

        try:
            for idx, row in enumerate(payload.holidays, start=1):
                try:
                    async with self.session.begin_nested():
                        await assert_attendance_period_editable(
                            self.session,
                            company_id,
                            row.holiday_date,
                            action=f"import holiday on locked date {row.holiday_date}",
                            allow_retroactive=False,
                            actor_role=actor_role,
                        )
                        resolved_branch_id, resolved_branch, branch_err = await self.repo.resolve_company_branch(
                            company_id, branch_id=row.branch_id, branch_name=row.branch
                        )
                        if branch_err:
                            raise ValidationException(message=branch_err, field="branch")

                        sig = _holiday_scope_signature(
                            branch_id=resolved_branch_id,
                            branch=resolved_branch,
                            country=row.country,
                            state=row.state,
                            department=row.department,
                        )
                        batch_key = (row.holiday_date, sig)
                        if batch_key in seen_batch_keys:
                            raise ConflictException(
                                message=f"Duplicate holiday in import payload for {row.holiday_date} and identical scope.",
                                code="DUPLICATE_BATCH_ROW",
                            )
                        seen_batch_keys.add(batch_key)

                        existing = await self.repo.find_scope_conflict(
                            company_id,
                            holiday_date=row.holiday_date,
                            branch_id=resolved_branch_id,
                            branch=resolved_branch,
                            country=row.country,
                            state=row.state,
                            department=row.department,
                        )
                        if existing is not None:
                            if not payload.update_existing:
                                raise ConflictException(
                                    message=f"Holiday '{existing.holiday_name}' already exists for {row.holiday_date} with matching scope.",
                                    code="HOLIDAY_DUPLICATE",
                                )
                            existing.holiday_name = row.holiday_name
                            existing.holiday_type = row.holiday_type
                            existing.description = row.description
                            existing.is_recurring = row.is_recurring
                            existing.is_optional = bool(row.is_optional)
                            existing.updated_at = datetime.now(timezone.utc)
                            updated += 1
                        else:
                            await self.repo.create_holiday(
                                company_id,
                                holiday_name=row.holiday_name,
                                holiday_date=row.holiday_date,
                                holiday_type=row.holiday_type,
                                branch_id=resolved_branch_id,
                                branch=resolved_branch,
                                country=row.country,
                                state=row.state,
                                department=row.department,
                                description=row.description,
                                is_recurring=row.is_recurring,
                                is_optional=bool(row.is_optional),
                                created_by=actor_id,
                            )
                            created += 1
                except (AppException, HTTPException, ValueError) as exc:
                    msg = exc.message if isinstance(exc, AppException) else getattr(exc, "detail", str(exc))
                    errors.append({"row": idx, "error": str(msg)})
                    failed += 1
                    skipped += 1

            if errors and payload.mode == "atomic":
                await self.session.rollback()
                self._release_import_submission(company_id, idem_key)
                raise AppException(
                    message=f"Holiday import aborted with {len(errors)} validation/conflict error(s). No records were imported.",
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    code="HOLIDAY_IMPORT_FAILED",
                    errors=[{"field": f"row_{e['row']}", "message": e["error"]} for e in errors],
                )

            self.session.add(
                create_audit_entry(
                    action="holiday.import",
                    company_id=company_id,
                    user_id=actor_id,
                    entity_type="holiday_import",
                    details=f"Imported holidays: created={created}, updated={updated}, skipped={skipped}",
                    metadata_json=json.dumps({"idempotency_key": idem_key, "mode": payload.mode}),
                )
            )
            await self.session.commit()
            await invalidate_holidays_cache(str(company_id))
            return HolidayImportResult(
                created=created,
                updated=updated,
                skipped=skipped,
                failed=failed,
                rolled_back=False,
                errors=errors,
            )
        except AppException:
            raise
        except Exception as exc:
            await self.session.rollback()
            self._release_import_submission(company_id, idem_key)
            logger.exception("import_holidays failed", exc_info=exc)
            raise DatabaseException() from exc

    async def import_holidays_file(
        self,
        company_id: uuid.UUID,
        file: UploadFile,
        *,
        mode: Literal["atomic", "partial"] = "atomic",
        update_existing: bool = False,
        actor_id: uuid.UUID | None = None,
        actor_role: str | None = None,
        header_idempotency_key: str | None = None,
    ) -> HolidayImportResult:
        filename = (file.filename or "").strip()
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in {"csv", "xlsx"}:
            raise AppException(
                message="Unsupported file type. Only .csv and .xlsx files are accepted.",
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                code="UNSUPPORTED_FILE_TYPE",
            )

        raw_bytes = await file.read()
        if not raw_bytes:
            raise ValidationException(message="Uploaded holiday file is empty.")
        if len(raw_bytes) > MAX_HOLIDAY_IMPORT_BYTES:
            raise AppException(
                message="Uploaded file exceeds the 5 MB limit.",
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                code="FILE_TOO_LARGE",
            )

        raw_rows: list[tuple[int, dict[str, Any]]] = []
        parse_errors: list[dict[str, str | None]] = []

        if ext == "csv":
            try:
                text_data = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise ValidationException(message="CSV file must be UTF-8 encoded.") from exc
            reader = csv.DictReader(io.StringIO(text_data))
            if not reader.fieldnames:
                raise ValidationException(message="CSV file is missing a header row.")
            for row_idx, r in enumerate(reader, start=2):
                normalized = {str(k).strip().lower(): v for k, v in r.items() if k is not None}
                if not any(str(v or "").strip() for v in normalized.values()):
                    continue
                raw_rows.append((row_idx, normalized))
        else:
            import openpyxl

            try:
                wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
                ws = wb.active
                rows_iter = ws.iter_rows(values_only=True)
                header_row = next(rows_iter, None)
                if not header_row:
                    raise ValidationException(message="Excel worksheet is empty.")
                headers = [str(h or "").strip().lower() for h in header_row]
                for row_idx, vals in enumerate(rows_iter, start=2):
                    if not any(v is not None and str(v).strip() != "" for v in vals):
                        continue
                    row_dict = {headers[i]: vals[i] for i in range(min(len(headers), len(vals))) if headers[i]}
                    raw_rows.append((row_idx, row_dict))
                wb.close()
            except AppException:
                raise
            except Exception as exc:
                raise ValidationException(message=f"Invalid .xlsx workbook: {exc}") from exc

        if not raw_rows:
            raise ValidationException(message="No holiday rows found in uploaded file.")
        if len(raw_rows) > MAX_HOLIDAY_IMPORT_ROWS:
            raise ValidationException(message=f"Import exceeds maximum {MAX_HOLIDAY_IMPORT_ROWS} rows per file.")

        parsed_rows: list[HolidayImportRow] = []
        for line_no, raw in raw_rows:
            raw_date = raw.get("holiday_date") or raw.get("date")
            if isinstance(raw_date, datetime):
                raw_date = raw_date.date().isoformat()
            elif isinstance(raw_date, date):
                raw_date = raw_date.isoformat()
            elif raw_date is not None:
                raw_date = str(raw_date).strip()

            raw_is_rec = raw.get("is_recurring")
            is_rec = str(raw_is_rec).strip().lower() in {"true", "1", "yes", "y"} if raw_is_rec is not None else False
            raw_is_opt = raw.get("is_optional")
            is_opt = (
                str(raw_is_opt).strip().lower() in {"true", "1", "yes", "y"}
                if raw_is_opt is not None and str(raw_is_opt).strip() != ""
                else None
            )

            try:
                row_obj = HolidayImportRow(
                    holiday_date=raw_date,
                    holiday_name=str(raw.get("holiday_name") or raw.get("name") or raw.get("title") or "").strip(),
                    holiday_type=str(raw.get("holiday_type") or raw.get("type") or "COMPANY_HOLIDAY").strip(),
                    branch=str(raw.get("branch")).strip() if raw.get("branch") is not None else None,
                    country=str(raw.get("country")).strip() if raw.get("country") is not None else None,
                    state=str(raw.get("state")).strip() if raw.get("state") is not None else None,
                    department=str(raw.get("department")).strip() if raw.get("department") is not None else None,
                    description=str(raw.get("description")).strip() if raw.get("description") is not None else None,
                    is_recurring=is_rec,
                    is_optional=is_opt,
                )
                parsed_rows.append(row_obj)
            except Exception as exc:
                parse_errors.append({"field": f"row_{line_no}", "message": str(exc)})

        if parse_errors and mode == "atomic":
            raise AppException(
                message=f"Holiday file validation failed on {len(parse_errors)} row(s).",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                code="HOLIDAY_FILE_VALIDATION_FAILED",
                errors=parse_errors,
            )

        file_digest = hashlib.sha256(raw_bytes).hexdigest()
        req = HolidayImportRequest(
            holidays=parsed_rows,
            mode=mode,
            update_existing=update_existing,
            idempotency_key=header_idempotency_key or f"file:{file_digest}",
        )
        res = await self.import_holidays(
            company_id,
            req,
            actor_id=actor_id,
            actor_role=actor_role,
            header_idempotency_key=req.idempotency_key,
        )
        if parse_errors:
            res.errors.extend([{"row": e["field"], "error": e["message"]} for e in parse_errors])
            res.failed += len(parse_errors)
            res.skipped += len(parse_errors)
        return res

    async def export_holidays_csv(
        self,
        company_id: uuid.UUID,
        *,
        year: int | None = None,
        branch: str | None = None,
        include_archived: bool = False,
    ) -> str:
        items = await self.list_holidays(
            company_id,
            year=year,
            branch=branch,
            include_archived=include_archived,
        )
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "holiday_date",
                "holiday_name",
                "holiday_type",
                "branch",
                "country",
                "state",
                "department",
                "is_recurring",
                "is_optional",
                "is_archived",
                "description",
            ]
        )
        for h in items:
            writer.writerow(
                [
                    (h.projected_date or h.holiday_date).isoformat(),
                    _sanitize_csv_cell(h.holiday_name),
                    _sanitize_csv_cell(h.holiday_type),
                    _sanitize_csv_cell(h.branch),
                    _sanitize_csv_cell(h.country),
                    _sanitize_csv_cell(h.state),
                    _sanitize_csv_cell(h.department),
                    str(h.is_recurring).lower(),
                    str(h.is_optional).lower(),
                    str(h.is_archived).lower(),
                    _sanitize_csv_cell(h.description),
                ]
            )
        return output.getvalue()

    # ------------------------------------------------------------------
    # Meetings Operations (tenant isolated)
    # ------------------------------------------------------------------

    async def create_meeting(
        self, company_id: uuid.UUID, user_id: uuid.UUID, payload: MeetingCreate
    ) -> MeetingResponse:
        logger.info("create_meeting | company_id=%s | title=%s | date=%s", company_id, payload.meeting_title, payload.meeting_date)
        try:
            overlapping = await self.repo.check_organizer_overlap(
                company_id=company_id,
                organizer_id=user_id,
                meeting_date=payload.meeting_date,
                start_time=payload.start_time,
                end_time=payload.end_time,
            )
            if overlapping:
                raise ConflictException(message="You have an overlapping meeting scheduled at this time.")

            if payload.participant_employee_ids:
                valid_emps = set(
                    (
                        await self.session.execute(
                            select(Employee.id).where(
                                and_(
                                    Employee.company_id == company_id,
                                    Employee.id.in_(payload.participant_employee_ids),
                                    Employee.is_deleted == False,  # noqa: E712
                                )
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                invalid = set(payload.participant_employee_ids) - valid_emps
                if invalid:
                    raise ValidationException(message="One or more invited employees do not belong to your company.")

            meet_kwargs = payload.model_dump(exclude={"participant_employee_ids"})
            meet_kwargs["organizer_id"] = user_id
            meet_kwargs["meeting_mode"] = payload.meeting_mode.upper()
            meet_kwargs["status"] = "SCHEDULED"

            meeting = await self.repo.create_meeting(company_id, **meet_kwargs)
            for emp_uuid in payload.participant_employee_ids:
                await self.repo.add_meeting_participant(meeting.id, emp_uuid)

            await self.session.commit()
            full_meeting = await self.repo.get_meeting_by_id(meeting.id, company_id)
            return MeetingResponse.model_validate(full_meeting)
        except (ConflictException, AppException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_meeting: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_meeting(self, company_id: uuid.UUID, meeting_uuid: uuid.UUID) -> MeetingResponse:
        try:
            meeting = await self.repo.get_meeting_by_id(meeting_uuid, company_id)
            if not meeting:
                raise NotFoundException(message="Meeting not found.")
            return MeetingResponse.model_validate(meeting)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_meeting: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_meeting(
        self, company_id: uuid.UUID, meeting_uuid: uuid.UUID, payload: MeetingCreate
    ) -> MeetingResponse:
        try:
            meeting = await self.repo.get_meeting_by_id(meeting_uuid, company_id)
            if not meeting:
                raise NotFoundException(message="Meeting not found.")

            overlapping = await self.repo.check_organizer_overlap(
                company_id=company_id,
                organizer_id=meeting.organizer_id,
                meeting_date=payload.meeting_date,
                start_time=payload.start_time,
                end_time=payload.end_time,
                exclude_meeting_id=meeting_uuid,
            )
            if overlapping:
                raise ConflictException(message="You have an overlapping meeting scheduled at this time.")

            meet_data = payload.model_dump(exclude={"participant_employee_ids"})
            meet_data["meeting_mode"] = payload.meeting_mode.upper()

            await self.repo.update_meeting(meeting_uuid, company_id, **meet_data)
            await self.repo.clear_meeting_participants(meeting_uuid)
            for emp_uuid in payload.participant_employee_ids:
                await self.repo.add_meeting_participant(meeting_uuid, emp_uuid)

            await self.session.commit()
            updated = await self.repo.get_meeting_by_id(meeting_uuid, company_id)
            return MeetingResponse.model_validate(updated)
        except (ConflictException, AppException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_meeting: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def delete_meeting(self, company_id: uuid.UUID, meeting_uuid: uuid.UUID) -> None:
        try:
            meeting = await self.repo.get_meeting_by_id(meeting_uuid, company_id)
            if not meeting:
                raise NotFoundException(message="Meeting not found.")
            await self.repo.delete_meeting(meeting_uuid, company_id)
            await self.session.commit()
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("delete_meeting: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def list_meetings(
        self,
        company_id: uuid.UUID,
        organizer_id: uuid.UUID | None = None,
        meeting_date: date | None = None,
        status: str | None = None,
    ) -> list[MeetingResponse]:
        try:
            meetings = await self.repo.list_meetings(company_id, organizer_id, meeting_date, status)
            return [MeetingResponse.model_validate(m) for m in meetings]
        except SQLAlchemyError as exc:
            logger.exception("list_meetings: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Birthdays & Anniversaries Calculators (tenant isolated)
    # ------------------------------------------------------------------

    async def get_birthdays(self, company_id: uuid.UUID, target_date: date) -> list[BirthdayListItem]:
        try:
            employees = await self.repo.get_birthdays_by_date(company_id, target_date)
            results = []
            for emp in employees:
                age = target_date.year - emp.date_of_birth.year if emp.date_of_birth else 0
                results.append(
                    BirthdayListItem(
                        employee_name=f"{emp.first_name} {emp.last_name}",
                        department=emp.department or "General",
                        designation=emp.designation or "Employee",
                        age=age,
                    )
                )
            return results
        except SQLAlchemyError as exc:
            logger.exception("get_birthdays: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_anniversaries(self, company_id: uuid.UUID, target_date: date) -> list[AnniversaryListItem]:
        try:
            employees = await self.repo.get_anniversaries_by_date(company_id, target_date)
            results = []
            for emp in employees:
                years = target_date.year - emp.joining_date.year if emp.joining_date else 0
                results.append(
                    AnniversaryListItem(
                        employee_name=f"{emp.first_name} {emp.last_name}",
                        department=emp.department or "General",
                        years_completed=max(0, years),
                    )
                )
            return results
        except SQLAlchemyError as exc:
            logger.exception("get_anniversaries: db error", exc_info=exc)
            raise DatabaseException() from exc

    # ------------------------------------------------------------------
    # Dashboard Aggregation (company timezone + branch isolated)
    # ------------------------------------------------------------------

    async def get_dashboard(self, company_id: uuid.UUID, user_id: uuid.UUID) -> CalendarDashboardView:
        try:
            tz = await get_company_tz(self.session, str(company_id))
            today = company_today(tz)
            upcoming_limit = today + timedelta(days=30)

            employee = await self.employee_repo.get_by_user_id(user_id)
            dept = employee.department if employee and employee.company_id == company_id else None

            today_events = await self.repo.list_events(
                company_id, start_date=today, end_date=today, status="PUBLISHED"
            )

            emp_holidays = await self.list_employee_holidays(company_id, user_id, year=today.year)
            if upcoming_limit.year != today.year:
                emp_holidays.extend(
                    await self.list_employee_holidays(company_id, user_id, year=upcoming_limit.year)
                )
            upcoming_holidays = [
                h for h in emp_holidays if today <= (h.projected_date or h.holiday_date) <= upcoming_limit
            ]

            birthdays = await self.get_birthdays(company_id, today)
            anniversaries = await self.get_anniversaries(company_id, today)
            today_meetings = await self.repo.list_meetings(
                company_id, meeting_date=today, status="SCHEDULED"
            )
            all_events = await self.repo.list_events(
                company_id,
                event_type="Company Event",
                start_date=today,
                end_date=upcoming_limit,
                status="PUBLISHED",
            )
            upcoming_company_events = [e for e in all_events if e.visibility == "PUBLIC"]

            department_events = []
            if dept:
                department_events = await self.repo.list_events(
                    company_id, department=dept, status="PUBLISHED"
                )

            return CalendarDashboardView(
                today_events=[CalendarEventResponse.model_validate(e) for e in today_events],
                upcoming_holidays=upcoming_holidays,
                upcoming_birthdays=birthdays,
                upcoming_anniversaries=anniversaries,
                today_meetings=[MeetingResponse.model_validate(m) for m in today_meetings],
                upcoming_company_events=[CalendarEventResponse.model_validate(e) for e in upcoming_company_events],
                department_events=[CalendarEventResponse.model_validate(e) for e in department_events],
            )
        except SQLAlchemyError as exc:
            logger.exception("get_dashboard: db error", exc_info=exc)
            raise DatabaseException() from exc


async def get_calendar_service(
    session: AsyncSession = Depends(get_db_session),
) -> CalendarService:
    return CalendarService(
        session=session,
        repo=CalendarRepository(session),
        employee_repo=EmployeeRepository(session),
    )
