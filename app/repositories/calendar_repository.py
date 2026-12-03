"""Calendar Management repository layer: direct database operations."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, time
from typing import Any

from sqlalchemy import and_, func, or_, select, update, delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.attendance.models.office_location import OfficeLocation
from app.models.calendar import (
    CalendarEvent,
    EmployeeOptionalHolidaySelection,
    HolidayCalendar,
    Meeting,
    MeetingParticipant,
    CalendarNotification,
    EventReminder,
)
from app.models.company import Branch
from app.models.employee import Employee
from app.models.user import User

logger = logging.getLogger(__name__)


def _norm_opt(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned.lower() if cleaned else None


class CalendarRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _event_active_filter(self):
        return CalendarEvent.is_deleted == False  # noqa: E712

    # ------------------------------------------------------------------
    # CalendarEvent CRUD (explicit company_id scoped)
    # ------------------------------------------------------------------

    async def create_event(self, company_id: uuid.UUID, **kwargs: Any) -> CalendarEvent:
        kwargs["company_id"] = company_id
        obj = CalendarEvent(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_event_by_id(
        self, event_uuid: uuid.UUID, company_id: uuid.UUID
    ) -> CalendarEvent | None:
        result = await self.session.execute(
            select(CalendarEvent)
            .where(
                and_(
                    CalendarEvent.id == event_uuid,
                    CalendarEvent.company_id == company_id,
                    self._event_active_filter(),
                )
            )
            .options(selectinload(CalendarEvent.reminders))
        )
        return result.scalar_one_or_none()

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
    ) -> list[CalendarEvent]:
        stmt = select(CalendarEvent).where(
            and_(CalendarEvent.company_id == company_id, self._event_active_filter())
        )

        if event_type:
            stmt = stmt.where(CalendarEvent.event_type == event_type)
        if department:
            stmt = stmt.where(CalendarEvent.department == department)
        if branch:
            stmt = stmt.where(CalendarEvent.branch == branch)
        if status:
            stmt = stmt.where(CalendarEvent.status == status.upper())
        if visibility:
            stmt = stmt.where(CalendarEvent.visibility == visibility.upper())
        if start_date:
            stmt = stmt.where(CalendarEvent.end_date >= start_date)
        if end_date:
            stmt = stmt.where(CalendarEvent.start_date <= end_date)
        if search:
            pattern = f"%{search}%"
            stmt = stmt.where(
                or_(
                    CalendarEvent.title.ilike(pattern),
                    CalendarEvent.description.ilike(pattern),
                )
            )

        stmt = stmt.order_by(CalendarEvent.start_date.asc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def update_event(self, event_uuid: uuid.UUID, company_id: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(CalendarEvent)
            .where(and_(CalendarEvent.id == event_uuid, CalendarEvent.company_id == company_id))
            .values(**kwargs)
        )

    async def soft_delete_event(self, event_uuid: uuid.UUID, company_id: uuid.UUID) -> None:
        await self.session.execute(
            update(CalendarEvent)
            .where(and_(CalendarEvent.id == event_uuid, CalendarEvent.company_id == company_id))
            .values(is_deleted=True, deleted_at=func.now())
        )

    # ------------------------------------------------------------------
    # Branch & Employee Resolution Helpers
    # ------------------------------------------------------------------

    async def resolve_company_branch(
        self,
        company_id: uuid.UUID,
        *,
        branch_id: uuid.UUID | None = None,
        branch_name: str | None = None,
    ) -> tuple[uuid.UUID | None, str | None, str | None]:
        """Resolve and validate branch identifier/name against tenant branches/locations.

        Returns (resolved_branch_id, canonical_branch_name, error_reason).
        """
        clean_name = branch_name.strip() if branch_name and branch_name.strip() else None

        active_branches = (
            await self.session.execute(
                select(Branch).where(and_(Branch.company_id == company_id, Branch.is_active == True))  # noqa: E712
            )
        ).scalars().all()

        if branch_id is not None:
            branch_row = next((b for b in active_branches if b.id == branch_id), None)
            if branch_row is None:
                return None, None, "Branch not found or inactive for this organization."
            if clean_name and clean_name.lower() not in {branch_row.name.strip().lower(), branch_row.code.strip().lower()}:
                return None, None, f"branch '{clean_name}' does not match branch_id '{branch_id}' ({branch_row.name})."
            return branch_row.id, branch_row.name.strip(), None

        if clean_name is None:
            return None, None, None

        lowered = clean_name.lower()
        matched_branch = next(
            (
                b
                for b in active_branches
                if b.name.strip().lower() == lowered or b.code.strip().lower() == lowered
            ),
            None,
        )
        if matched_branch is not None:
            return matched_branch.id, matched_branch.name.strip(), None

        office_branches = (
            await self.session.execute(
                select(OfficeLocation.branch).where(
                    and_(
                        OfficeLocation.company_id == company_id,
                        OfficeLocation.is_active == True,  # noqa: E712
                        OfficeLocation.branch.is_not(None),
                    )
                )
            )
        ).scalars().all()
        matched_loc = next((ob.strip() for ob in office_branches if ob and ob.strip().lower() == lowered), None)
        if matched_loc is not None:
            return None, matched_loc, None

        if active_branches:
            return None, None, f"Unknown or inactive branch '{clean_name}' for this organization."

        # Company has not populated formal Branch records yet; preserve normalized label
        return None, clean_name, None

    # ------------------------------------------------------------------
    # HolidayCalendar CRUD (explicit company_id scoped)
    # ------------------------------------------------------------------

    async def create_holiday(self, company_id: uuid.UUID, **kwargs: Any) -> HolidayCalendar:
        kwargs["company_id"] = company_id
        obj = HolidayCalendar(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_holiday_by_id(
        self,
        holiday_uuid: uuid.UUID,
        company_id: uuid.UUID,
        *,
        for_update: bool = False,
    ) -> HolidayCalendar | None:
        stmt = select(HolidayCalendar).where(
            and_(
                HolidayCalendar.id == holiday_uuid,
                HolidayCalendar.company_id == company_id,
            )
        )
        if for_update:
            stmt = stmt.with_for_update()
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def find_scope_conflict(
        self,
        company_id: uuid.UUID,
        *,
        holiday_date: date,
        branch_id: uuid.UUID | None,
        branch: str | None,
        country: str | None,
        state: str | None,
        department: str | None,
        exclude_id: uuid.UUID | None = None,
    ) -> HolidayCalendar | None:
        """Lock same-date active holidays for tenant and check exact scope collision."""
        stmt = (
            select(HolidayCalendar)
            .where(
                and_(
                    HolidayCalendar.company_id == company_id,
                    HolidayCalendar.holiday_date == holiday_date,
                    HolidayCalendar.is_archived == False,  # noqa: E712
                )
            )
            .with_for_update()
        )
        if exclude_id is not None:
            stmt = stmt.where(HolidayCalendar.id != exclude_id)

        candidates = list((await self.session.execute(stmt)).scalars().all())
        target_sig = (
            branch_id,
            None if branch_id else _norm_opt(branch),
            _norm_opt(country),
            _norm_opt(state),
            _norm_opt(department),
        )
        for row in candidates:
            row_sig = (
                row.branch_id,
                None if row.branch_id else _norm_opt(row.branch),
                _norm_opt(row.country),
                _norm_opt(row.state),
                _norm_opt(row.department),
            )
            if row_sig == target_sig:
                return row
            # Also block duplicate branch_id even if department=None overlaps same branch text
            if (
                branch_id is not None
                and row.branch_id == branch_id
                and _norm_opt(department) is None
                and _norm_opt(row.department) is None
            ):
                return row
        return None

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
        include_company_wide: bool = True,
        company_wide_only: bool = False,
    ) -> list[HolidayCalendar]:
        stmt = select(HolidayCalendar).where(HolidayCalendar.company_id == company_id)

        if not include_archived:
            stmt = stmt.where(HolidayCalendar.is_archived == False)  # noqa: E712
        if not include_optional:
            stmt = stmt.where(HolidayCalendar.is_optional == False)  # noqa: E712

        if company_wide_only:
            stmt = stmt.where(
                and_(
                    HolidayCalendar.branch_id.is_(None),
                    HolidayCalendar.branch.is_(None),
                )
            )
        elif branch_id is not None or (branch and branch.strip()):
            branch_clauses = []
            if branch_id is not None:
                branch_clauses.append(HolidayCalendar.branch_id == branch_id)
            if branch and branch.strip():
                branch_clauses.append(func.lower(func.trim(HolidayCalendar.branch)) == branch.strip().lower())
            if include_company_wide:
                branch_clauses.append(and_(HolidayCalendar.branch_id.is_(None), HolidayCalendar.branch.is_(None)))
            stmt = stmt.where(or_(*branch_clauses))

        if country and country.strip():
            c_low = country.strip().lower()
            stmt = stmt.where(or_(HolidayCalendar.country.is_(None), func.lower(func.trim(HolidayCalendar.country)) == c_low))
        if state and state.strip():
            s_low = state.strip().lower()
            stmt = stmt.where(or_(HolidayCalendar.state.is_(None), func.lower(func.trim(HolidayCalendar.state)) == s_low))
        if department and department.strip():
            d_low = department.strip().lower()
            stmt = stmt.where(
                or_(HolidayCalendar.department.is_(None), func.lower(func.trim(HolidayCalendar.department)) == d_low)
            )

        if year is not None:
            stmt = stmt.where(
                or_(
                    func.extract("year", HolidayCalendar.holiday_date) == year,
                    and_(
                        HolidayCalendar.is_recurring == True,  # noqa: E712
                        func.extract("year", HolidayCalendar.holiday_date) <= year,
                    ),
                )
            )

        stmt = stmt.order_by(HolidayCalendar.holiday_date.asc(), HolidayCalendar.holiday_name.asc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def update_holiday(self, holiday_uuid: uuid.UUID, company_id: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(HolidayCalendar)
            .where(and_(HolidayCalendar.id == holiday_uuid, HolidayCalendar.company_id == company_id))
            .values(**kwargs)
        )

    async def delete_holiday(self, holiday_uuid: uuid.UUID, company_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(HolidayCalendar).where(
                and_(HolidayCalendar.id == holiday_uuid, HolidayCalendar.company_id == company_id)
            )
        )

    # ------------------------------------------------------------------
    # Employee Optional Holiday Selection CRUD
    # ------------------------------------------------------------------

    async def create_optional_selection(self, company_id: uuid.UUID, **kwargs: Any) -> EmployeeOptionalHolidaySelection:
        kwargs["company_id"] = company_id
        obj = EmployeeOptionalHolidaySelection(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_optional_selection_by_id(
        self,
        selection_id: uuid.UUID,
        company_id: uuid.UUID,
        *,
        for_update: bool = False,
    ) -> EmployeeOptionalHolidaySelection | None:
        stmt = select(EmployeeOptionalHolidaySelection).where(
            and_(
                EmployeeOptionalHolidaySelection.id == selection_id,
                EmployeeOptionalHolidaySelection.company_id == company_id,
            )
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def get_employee_optional_selection(
        self,
        company_id: uuid.UUID,
        employee_id: uuid.UUID,
        holiday_id: uuid.UUID,
        *,
        for_update: bool = False,
    ) -> EmployeeOptionalHolidaySelection | None:
        stmt = select(EmployeeOptionalHolidaySelection).where(
            and_(
                EmployeeOptionalHolidaySelection.company_id == company_id,
                EmployeeOptionalHolidaySelection.employee_id == employee_id,
                EmployeeOptionalHolidaySelection.holiday_id == holiday_id,
            )
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def list_optional_selections(
        self,
        company_id: uuid.UUID,
        *,
        employee_id: uuid.UUID | None = None,
        status_filter: str | None = None,
        year: int | None = None,
    ) -> list[EmployeeOptionalHolidaySelection]:
        stmt = select(EmployeeOptionalHolidaySelection).where(
            EmployeeOptionalHolidaySelection.company_id == company_id
        )
        if employee_id is not None:
            stmt = stmt.where(EmployeeOptionalHolidaySelection.employee_id == employee_id)
        if status_filter:
            stmt = stmt.where(EmployeeOptionalHolidaySelection.status == status_filter.strip().upper())
        if year is not None:
            stmt = stmt.where(EmployeeOptionalHolidaySelection.holiday_year == year)
        stmt = stmt.order_by(EmployeeOptionalHolidaySelection.created_at.desc())
        return list((await self.session.execute(stmt)).scalars().all())

    # ------------------------------------------------------------------
    # Meeting & Participant CRUD (explicit company_id scoped)
    # ------------------------------------------------------------------

    async def create_meeting(self, company_id: uuid.UUID, **kwargs: Any) -> Meeting:
        kwargs["company_id"] = company_id
        obj = Meeting(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_meeting_by_id(
        self, meeting_uuid: uuid.UUID, company_id: uuid.UUID
    ) -> Meeting | None:
        result = await self.session.execute(
            select(Meeting)
            .where(and_(Meeting.id == meeting_uuid, Meeting.company_id == company_id))
            .options(
                selectinload(Meeting.organizer),
                selectinload(Meeting.participants).selectinload(MeetingParticipant.employee),
                selectinload(Meeting.reminders),
            )
        )
        return result.scalar_one_or_none()

    async def list_meetings(
        self,
        company_id: uuid.UUID,
        organizer_id: uuid.UUID | None = None,
        meeting_date: date | None = None,
        status: str | None = None,
    ) -> list[Meeting]:
        stmt = (
            select(Meeting)
            .where(Meeting.company_id == company_id)
            .options(
                selectinload(Meeting.organizer),
                selectinload(Meeting.participants).selectinload(MeetingParticipant.employee),
            )
        )
        if organizer_id:
            stmt = stmt.where(Meeting.organizer_id == organizer_id)
        if meeting_date:
            stmt = stmt.where(Meeting.meeting_date == meeting_date)
        if status:
            stmt = stmt.where(Meeting.status == status.upper())

        stmt = stmt.order_by(Meeting.meeting_date.asc(), Meeting.start_time.asc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def update_meeting(self, meeting_uuid: uuid.UUID, company_id: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(Meeting)
            .where(and_(Meeting.id == meeting_uuid, Meeting.company_id == company_id))
            .values(**kwargs)
        )

    async def delete_meeting(self, meeting_uuid: uuid.UUID, company_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(Meeting).where(and_(Meeting.id == meeting_uuid, Meeting.company_id == company_id))
        )

    async def add_meeting_participant(self, meeting_uuid: uuid.UUID, employee_uuid: uuid.UUID) -> MeetingParticipant:
        obj = MeetingParticipant(meeting_id=meeting_uuid, employee_id=employee_uuid)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def clear_meeting_participants(self, meeting_uuid: uuid.UUID) -> None:
        await self.session.execute(
            delete(MeetingParticipant).where(MeetingParticipant.meeting_id == meeting_uuid)
        )

    async def check_organizer_overlap(
        self,
        company_id: uuid.UUID,
        organizer_id: uuid.UUID,
        meeting_date: date,
        start_time: time,
        end_time: time,
        exclude_meeting_id: uuid.UUID | None = None,
    ) -> bool:
        """Check if organizer has an overlapping meeting scheduled on the same date within company."""
        stmt = select(Meeting).where(
            and_(
                Meeting.company_id == company_id,
                Meeting.organizer_id == organizer_id,
                Meeting.meeting_date == meeting_date,
                Meeting.status == "SCHEDULED",
                or_(
                    and_(Meeting.start_time <= start_time, Meeting.end_time > start_time),
                    and_(Meeting.start_time < end_time, Meeting.end_time >= end_time),
                    and_(Meeting.start_time >= start_time, Meeting.end_time <= end_time),
                ),
            )
        )
        if exclude_meeting_id:
            stmt = stmt.where(Meeting.id != exclude_meeting_id)

        result = await self.session.execute(stmt)
        overlapping = result.scalars().first()
        return overlapping is not None

    # ------------------------------------------------------------------
    # Automated Birthday & Anniversary Query methods (explicit company_id scoped)
    # ------------------------------------------------------------------

    async def get_birthdays_by_date(self, company_id: uuid.UUID, target_date: date) -> list[Employee]:
        """Fetch active employees in company whose birthday matches target_date month and day."""
        stmt = select(Employee).where(
            and_(
                Employee.company_id == company_id,
                Employee.is_deleted == False,  # noqa: E712
                Employee.status == "ACTIVE",
                func.extract("month", Employee.date_of_birth) == target_date.month,
                func.extract("day", Employee.date_of_birth) == target_date.day,
            )
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_anniversaries_by_date(self, company_id: uuid.UUID, target_date: date) -> list[Employee]:
        """Fetch active employees in company whose joining anniversary matches target_date month and day."""
        stmt = select(Employee).where(
            and_(
                Employee.company_id == company_id,
                Employee.is_deleted == False,  # noqa: E712
                Employee.status == "ACTIVE",
                func.extract("month", Employee.joining_date) == target_date.month,
                func.extract("day", Employee.joining_date) == target_date.day,
            )
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Reminders & Notifications
    # ------------------------------------------------------------------

    async def add_reminder(self, **kwargs: Any) -> EventReminder:
        obj = EventReminder(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def clear_reminders(self, event_id: uuid.UUID | None = None, meeting_id: uuid.UUID | None = None) -> None:
        if event_id:
            await self.session.execute(delete(EventReminder).where(EventReminder.event_id == event_id))
        if meeting_id:
            await self.session.execute(delete(EventReminder).where(EventReminder.meeting_id == meeting_id))

    async def create_notification(self, **kwargs: Any) -> CalendarNotification:
        obj = CalendarNotification(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj
