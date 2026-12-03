"""Calendar Management API routes."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Response, UploadFile, status

from app.attendance.utils.timezone import company_today, get_company_tz
from app.core.rbac import (
    normalize_operational_role,
    require_tenant_admin,
    require_tenant_admin_or_manager,
    require_tenant_employee_or_above,
)
from app.schemas.auth import APIResponse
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
    HolidayOptionalReviewRequest,
    HolidayOptionalSelectRequest,
    HolidayOptionalSelectionResponse,
    HolidayResponse,
    HolidayUpdate,
    MeetingCreate,
    MeetingResponse,
)
from app.services.calendar_service import CalendarService, get_calendar_service

router = APIRouter(prefix="/calendar", tags=["Calendar Management"])


def _company_uuid(claims: dict) -> uuid.UUID:
    raw = claims.get("company_id")
    if not raw:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Company context missing.")
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid company context.") from exc


def _user_uuid(claims: dict) -> uuid.UUID:
    raw = claims.get("sub")
    if not raw:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User context missing.")
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid user context.") from exc


# ---------------------------------------------------------------------------
# Calendar Events Endpoints
# ---------------------------------------------------------------------------

@router.post(
    "/events",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[CalendarEventResponse],
    summary="Create a new calendar event",
)
async def create_event(
    payload: CalendarEventCreate,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[CalendarEventResponse]:
    """Create a new calendar event. Admin and HR only."""
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    res = await service.create_event(company_id, user_id, payload)
    return APIResponse[CalendarEventResponse](
        success=True,
        message="Calendar event created successfully.",
        data=res,
        errors=None,
    )


@router.get(
    "/events",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[CalendarEventResponse]],
    summary="List calendar events",
)
async def list_events(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    event_type: str | None = Query(None),
    department: str | None = Query(None),
    branch: str | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    visibility: str | None = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    search: str | None = Query(None),
) -> APIResponse[list[CalendarEventResponse]]:
    """List tenant-scoped calendar events with filters."""
    company_id = _company_uuid(claims)
    res = await service.list_events(
        company_id,
        event_type=event_type,
        department=department,
        branch=branch,
        status=status_filter,
        visibility=visibility,
        start_date=start_date,
        end_date=end_date,
        search=search,
    )
    return APIResponse[list[CalendarEventResponse]](
        success=True,
        message="Calendar events retrieved successfully.",
        data=res,
        errors=None,
    )


@router.get(
    "/events/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CalendarEventResponse],
    summary="Get calendar event details",
)
async def get_event(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[CalendarEventResponse]:
    """Retrieve full details of a tenant calendar event."""
    company_id = _company_uuid(claims)
    res = await service.get_event(company_id, id)
    return APIResponse[CalendarEventResponse](
        success=True,
        message="Calendar event details retrieved successfully.",
        data=res,
        errors=None,
    )


@router.put(
    "/events/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CalendarEventResponse],
    summary="Update calendar event",
)
async def update_event(
    id: uuid.UUID,
    payload: CalendarEventUpdate,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[CalendarEventResponse]:
    """Update calendar event details. Admin and HR only."""
    company_id = _company_uuid(claims)
    res = await service.update_event(company_id, id, payload)
    return APIResponse[CalendarEventResponse](
        success=True,
        message="Calendar event updated successfully.",
        data=res,
        errors=None,
    )


@router.delete(
    "/events/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Delete calendar event",
)
async def delete_event(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[None]:
    """Soft delete a calendar event. Admin and HR only."""
    company_id = _company_uuid(claims)
    await service.delete_event(company_id, id)
    return APIResponse[None](
        success=True,
        message="Calendar event deleted successfully.",
        data=None,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Holidays Endpoints (fixed literal paths placed BEFORE /{id})
# ---------------------------------------------------------------------------

@router.post(
    "/holidays",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[HolidayResponse],
    summary="Create a new holiday entry",
)
async def create_holiday(
    payload: HolidayCreate,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[HolidayResponse]:
    """Create a validated tenant holiday with branch/region/optional scope and payroll lock protection."""
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    role = normalize_operational_role(claims)
    res = await service.create_holiday(company_id, payload, actor_id=user_id, actor_role=role)
    return APIResponse[HolidayResponse](
        success=True,
        message="Holiday created successfully.",
        data=res,
        errors=None,
    )


@router.get(
    "/holidays",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[HolidayResponse]],
    summary="List tenant holidays",
)
async def list_holidays(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    branch: str | None = Query(None),
    branch_id: uuid.UUID | None = Query(None),
    country: str | None = Query(None),
    state: str | None = Query(None),
    department: str | None = Query(None),
    year: int | None = Query(None, ge=1900, le=2200),
    include_archived: bool = Query(False),
    include_optional: bool = Query(True),
    company_wide_only: bool = Query(False),
) -> APIResponse[list[HolidayResponse]]:
    """List holidays for caller's organization with branch/regional/year filters."""
    company_id = _company_uuid(claims)
    role = normalize_operational_role(claims)
    if include_archived and role not in {"hr_admin", "it_admin"}:
        include_archived = False

    if role == "employee" or role == "intern":
        # Non-admin employees receive only applicable holidays (never unrelated regional/branch holidays)
        res = await service.list_employee_holidays(company_id, _user_uuid(claims), year=year)
    else:
        res = await service.list_holidays(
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
    return APIResponse[list[HolidayResponse]](
        success=True,
        message="Holidays list retrieved.",
        data=res,
        errors=None,
    )


@router.get(
    "/holidays/my",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[HolidayResponse]],
    summary="Get holidays applicable to signed-in employee",
)
async def list_my_holidays(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    year: int | None = Query(None, ge=1900, le=2200),
) -> APIResponse[list[HolidayResponse]]:
    """Return company-wide and branch/department/state-matched holidays plus optional holiday selection state."""
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    res = await service.list_employee_holidays(company_id, user_id, year=year)
    return APIResponse[list[HolidayResponse]](
        success=True,
        message="Applicable employee holidays retrieved.",
        data=res,
        errors=None,
    )


@router.get(
    "/holidays/export",
    status_code=status.HTTP_200_OK,
    summary="Export holidays as formula-safe CSV",
)
async def export_holidays(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    year: int | None = Query(None, ge=1900, le=2200),
    branch: str | None = Query(None),
    include_archived: bool = Query(False),
) -> Response:
    company_id = _company_uuid(claims)
    role = normalize_operational_role(claims)
    if include_archived and role not in {"hr_admin", "it_admin"}:
        include_archived = False
    csv_text = await service.export_holidays_csv(
        company_id, year=year, branch=branch, include_archived=include_archived
    )
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="holidays.csv"'},
    )


@router.post(
    "/holidays/import",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[HolidayImportResult],
    summary="Import holidays from validated JSON payload",
)
async def import_holidays(
    payload: HolidayImportRequest,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> APIResponse[HolidayImportResult]:
    """Import holidays atomically (or in explicit partial mode) with duplicate and lock checks."""
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    role = normalize_operational_role(claims)
    res = await service.import_holidays(
        company_id,
        payload,
        actor_id=user_id,
        actor_role=role,
        header_idempotency_key=idempotency_key,
    )
    return APIResponse[HolidayImportResult](
        success=True,
        message=f"Holiday import completed: {res.created} created, {res.updated} updated, {res.skipped} skipped.",
        data=res,
        errors=None,
    )


@router.post(
    "/holidays/import-file",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[HolidayImportResult],
    summary="Import holidays from uploaded CSV or XLSX file",
)
async def import_holidays_file(
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    file: UploadFile = File(...),
    mode: Literal["atomic", "partial"] = Form("atomic"),
    update_existing: bool = Form(False),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> APIResponse[HolidayImportResult]:
    """Upload and validate .csv or .xlsx holiday sheet (<= 5 MB)."""
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    role = normalize_operational_role(claims)
    res = await service.import_holidays_file(
        company_id,
        file,
        mode=mode,
        update_existing=update_existing,
        actor_id=user_id,
        actor_role=role,
        header_idempotency_key=idempotency_key,
    )
    return APIResponse[HolidayImportResult](
        success=True,
        message=f"Holiday file import completed: {res.created} created, {res.updated} updated, {res.skipped} skipped.",
        data=res,
        errors=None,
    )


@router.get(
    "/holidays/optional/selections",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[HolidayOptionalSelectionResponse]],
    summary="List optional holiday selections (Admin/Manager view)",
)
async def list_optional_holiday_selections(
    claims: Annotated[dict, Depends(require_tenant_admin_or_manager)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    status_filter: str | None = Query(None, alias="status"),
    year: int | None = Query(None, ge=1900, le=2200),
    employee_id: uuid.UUID | None = Query(None),
) -> APIResponse[list[HolidayOptionalSelectionResponse]]:
    company_id = _company_uuid(claims)
    res = await service.list_optional_selections(
        company_id, status_filter=status_filter, year=year, employee_id=employee_id
    )
    return APIResponse[list[HolidayOptionalSelectionResponse]](
        success=True,
        message="Optional holiday selections retrieved.",
        data=res,
        errors=None,
    )


@router.post(
    "/holidays/optional/selections/{selection_id}/review",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HolidayOptionalSelectionResponse],
    summary="Approve or reject an optional holiday selection",
)
async def review_optional_holiday_selection(
    selection_id: uuid.UUID,
    payload: HolidayOptionalReviewRequest,
    claims: Annotated[dict, Depends(require_tenant_admin_or_manager)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[HolidayOptionalSelectionResponse]:
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    role = normalize_operational_role(claims)
    res = await service.review_optional_holiday(company_id, selection_id, user_id, role, payload)
    return APIResponse[HolidayOptionalSelectionResponse](
        success=True,
        message=f"Optional holiday selection {res.status.lower()}.",
        data=res,
        errors=None,
    )


@router.get(
    "/holidays/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HolidayResponse],
    summary="Get holiday detail by ID",
)
async def get_holiday(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[HolidayResponse]:
    company_id = _company_uuid(claims)
    res = await service.get_holiday(company_id, id)
    return APIResponse[HolidayResponse](
        success=True,
        message="Holiday retrieved successfully.",
        data=res,
        errors=None,
    )


@router.post(
    "/holidays/{id}/select",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[HolidayOptionalSelectionResponse],
    summary="Select an optional holiday (Employee)",
)
async def select_optional_holiday(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    payload: HolidayOptionalSelectRequest | None = None,
) -> APIResponse[HolidayOptionalSelectionResponse]:
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    res = await service.select_optional_holiday(company_id, user_id, id, payload)
    return APIResponse[HolidayOptionalSelectionResponse](
        success=True,
        message="Optional holiday selection submitted for approval.",
        data=res,
        errors=None,
    )


@router.post(
    "/holidays/{id}/archive",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HolidayResponse],
    summary="Archive a holiday",
)
async def archive_holiday(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[HolidayResponse]:
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    role = normalize_operational_role(claims)
    res = await service.archive_holiday(company_id, id, actor_id=user_id, actor_role=role)
    return APIResponse[HolidayResponse](
        success=True,
        message="Holiday archived successfully.",
        data=res,
        errors=None,
    )


@router.post(
    "/holidays/{id}/restore",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HolidayResponse],
    summary="Restore an archived holiday",
)
async def restore_holiday(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[HolidayResponse]:
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    role = normalize_operational_role(claims)
    res = await service.restore_holiday(company_id, id, actor_id=user_id, actor_role=role)
    return APIResponse[HolidayResponse](
        success=True,
        message="Holiday restored successfully.",
        data=res,
        errors=None,
    )


@router.put(
    "/holidays/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HolidayResponse],
    summary="Update holiday details",
)
async def update_holiday(
    id: uuid.UUID,
    payload: HolidayUpdate,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[HolidayResponse]:
    """Update holiday parameters. Admin and HR only."""
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    role = normalize_operational_role(claims)
    res = await service.update_holiday(company_id, id, payload, actor_id=user_id, actor_role=role)
    return APIResponse[HolidayResponse](
        success=True,
        message="Holiday updated successfully.",
        data=res,
        errors=None,
    )


@router.patch(
    "/holidays/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[HolidayResponse],
    summary="Partially update holiday details",
)
async def patch_holiday(
    id: uuid.UUID,
    payload: HolidayUpdate,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[HolidayResponse]:
    """Partially update holiday parameters. Admin and HR only."""
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    role = normalize_operational_role(claims)
    res = await service.update_holiday(company_id, id, payload, actor_id=user_id, actor_role=role)
    return APIResponse[HolidayResponse](
        success=True,
        message="Holiday updated successfully.",
        data=res,
        errors=None,
    )


@router.delete(
    "/holidays/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict | None],
    summary="Delete holiday entry",
)
async def delete_holiday(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_admin)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[dict | None]:
    """Delete unreferenced holiday or archive if referenced by approved optional selections."""
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    role = normalize_operational_role(claims)
    outcome = await service.delete_holiday(company_id, id, actor_id=user_id, actor_role=role)
    msg = (
        "Holiday archived to preserve historical selection records."
        if outcome.get("archived")
        else "Holiday deleted successfully."
    )
    return APIResponse[dict | None](
        success=True,
        message=msg,
        data=outcome,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Meetings Endpoints
# ---------------------------------------------------------------------------

@router.post(
    "/meetings",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[MeetingResponse],
    summary="Schedule a meeting",
)
async def create_meeting(
    payload: MeetingCreate,
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[MeetingResponse]:
    """Schedule a meeting. Organizer double booking is automatically blocked."""
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    res = await service.create_meeting(company_id, user_id, payload)
    return APIResponse[MeetingResponse](
        success=True,
        message="Meeting scheduled successfully.",
        data=res,
        errors=None,
    )


@router.get(
    "/meetings",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[MeetingResponse]],
    summary="List scheduled meetings",
)
async def list_meetings(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    organizer_id: uuid.UUID | None = Query(None),
    meeting_date: Optional[date] = Query(None),
    status_filter: str | None = Query(None, alias="status"),
) -> APIResponse[list[MeetingResponse]]:
    """List scheduled tenant meetings."""
    company_id = _company_uuid(claims)
    res = await service.list_meetings(
        company_id,
        organizer_id=organizer_id,
        meeting_date=meeting_date,
        status=status_filter,
    )
    return APIResponse[list[MeetingResponse]](
        success=True,
        message="Meetings list retrieved.",
        data=res,
        errors=None,
    )


@router.get(
    "/meetings/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[MeetingResponse],
    summary="Get meeting details by ID",
)
async def get_meeting(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[MeetingResponse]:
    """Get full details of meeting and invited participants."""
    company_id = _company_uuid(claims)
    res = await service.get_meeting(company_id, id)
    return APIResponse[MeetingResponse](
        success=True,
        message="Meeting details retrieved successfully.",
        data=res,
        errors=None,
    )


@router.put(
    "/meetings/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[MeetingResponse],
    summary="Update scheduled meeting",
)
async def update_meeting(
    id: uuid.UUID,
    payload: MeetingCreate,
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[MeetingResponse]:
    """Update meeting parameters. Validates organizer overlaps."""
    company_id = _company_uuid(claims)
    res = await service.update_meeting(company_id, id, payload)
    return APIResponse[MeetingResponse](
        success=True,
        message="Meeting updated successfully.",
        data=res,
        errors=None,
    )


@router.delete(
    "/meetings/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Cancel / delete meeting",
)
async def delete_meeting(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[None]:
    """Delete meeting schedule."""
    company_id = _company_uuid(claims)
    await service.delete_meeting(company_id, id)
    return APIResponse[None](
        success=True,
        message="Meeting cancelled successfully.",
        data=None,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Birthdays & Anniversaries Endpoints (company timezone aware)
# ---------------------------------------------------------------------------

@router.get(
    "/birthdays",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[BirthdayListItem]],
    summary="Get today's employee birthdays",
)
async def list_birthdays(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    target_date: Optional[date] = Query(None, description="Query date (defaults to company today)"),
) -> APIResponse[list[BirthdayListItem]]:
    """List active employee birthdays in company timezone."""
    company_id = _company_uuid(claims)
    if target_date is None:
        tz = await get_company_tz(service.session, str(company_id))
        query_date = company_today(tz)
    else:
        query_date = target_date
    res = await service.get_birthdays(company_id, query_date)
    return APIResponse[list[BirthdayListItem]](
        success=True,
        message="Birthdays retrieved.",
        data=res,
        errors=None,
    )


@router.get(
    "/anniversaries",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[AnniversaryListItem]],
    summary="Get today's employee work joining anniversaries",
)
async def list_anniversaries(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
    target_date: Optional[date] = Query(None, description="Query date (defaults to company today)"),
) -> APIResponse[list[AnniversaryListItem]]:
    """List active employee work anniversaries in company timezone."""
    company_id = _company_uuid(claims)
    if target_date is None:
        tz = await get_company_tz(service.session, str(company_id))
        query_date = company_today(tz)
    else:
        query_date = target_date
    res = await service.get_anniversaries(company_id, query_date)
    return APIResponse[list[AnniversaryListItem]](
        success=True,
        message="Anniversaries retrieved.",
        data=res,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Dashboard Aggregations
# ---------------------------------------------------------------------------

@router.get(
    "/dashboard",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[CalendarDashboardView],
    summary="Get calendar dashboard view",
)
async def get_dashboard(
    claims: Annotated[dict, Depends(require_tenant_employee_or_above)],
    service: Annotated[CalendarService, Depends(get_calendar_service)],
) -> APIResponse[CalendarDashboardView]:
    """Retrieve full unified calendar dashboard view for the caller."""
    company_id = _company_uuid(claims)
    user_id = _user_uuid(claims)
    res = await service.get_dashboard(company_id, user_id)
    return APIResponse[CalendarDashboardView](
        success=True,
        message="Calendar dashboard retrieved successfully.",
        data=res,
        errors=None,
    )
