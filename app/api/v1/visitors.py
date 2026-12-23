"""Visitors Management API v1."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.schemas.auth import APIResponse
from app.models.audit_log import create_audit_entry
from app.models.employee import Employee
from app.models.visitor import Visitor, VisitorIdempotencyKey
from app.models.user import User
from app.models.company import Company
from app.models.security_setting import RolePermission, SecurityPermission, SecurityRole


ADMIN_ROLES = {"org_owner", "hr_admin", "hr_manager", "admin", "company_admin", "it_admin", "executive"}
INACTIVE_HOST_STATES = {"DISABLED", "INACTIVE", "DEACTIVATED", "ARCHIVED", "TERMINATED", "EXITED", "DELETED"}
VISIT_STATUSES = {"scheduled", "checked_in", "checked_out", "cancelled"}


async def _visitor_access(claims: dict, db: AsyncSession, action: str) -> uuid.UUID | None:
    """Resolve current tenant membership and database-assigned visitor permissions."""
    role = str(claims.get("role") or "").strip().lower()
    if claims.get("is_super_admin") or role in {"super_admin", "superadmin", "platform_admin"}:
        raise HTTPException(status_code=403, detail="Visitor operations are tenant-only")
    company_id = await _get_company_id(claims)
    user_id = await _get_user_id(claims)
    user = (await db.execute(select(User).where(
        User.id == user_id, User.company_id == company_id,
        User.is_active.is_(True), User.is_deleted.is_(False),
    ))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=403, detail="Active tenant membership required")
    role = str(getattr(user.role, "value", user.role) or "").lower()
    if role in {"super_admin", "superadmin", "platform_admin"}:
        raise HTTPException(status_code=403, detail="Visitor operations are tenant-only")
    employee = (await db.execute(select(Employee).where(
        Employee.user_id == user_id, Employee.company_id == company_id,
        Employee.is_deleted.is_(False), Employee.is_active.is_(True),
    ))).scalar_one_or_none()
    if role in ADMIN_ROLES:
        return None
    role_codes = {role}
    if employee and employee.role:
        role_codes.add(str(employee.role).lower())
    permission = f"visitors.{action}"
    granted = (await db.execute(
        select(SecurityPermission.id)
        .join(RolePermission, RolePermission.permission_id == SecurityPermission.id)
        .join(SecurityRole, SecurityRole.id == RolePermission.role_id)
        .where(
            SecurityRole.company_id == company_id,
            SecurityRole.is_active.is_(True),
            func.lower(SecurityRole.role_code).in_(role_codes),
            SecurityPermission.permission_code.in_([permission, "visitors.*"]),
        ).limit(1)
    )).scalar_one_or_none()
    if granted is not None:
        return None
    raise HTTPException(status_code=403, detail="HR or Admin access required for visitor operations")


async def _validate_host(db: AsyncSession, company_id: uuid.UUID, host_id: uuid.UUID) -> Employee:
    host = (await db.execute(select(Employee).where(
        Employee.id == host_id, Employee.company_id == company_id,
        Employee.is_deleted.is_(False), Employee.is_active.is_(True),
    ))).scalar_one_or_none()
    if not host or str(host.status or "").upper() in INACTIVE_HOST_STATES or str(host.employment_status or "").upper() in INACTIVE_HOST_STATES:
        raise HTTPException(status_code=404, detail="Eligible host employee not found")
    return host


async def _company_timezone(db: AsyncSession, company_id: uuid.UUID) -> ZoneInfo:
    configured = (await db.execute(select(Company.timezone).where(Company.id == company_id))).scalar_one_or_none()
    try:
        return ZoneInfo(configured or "UTC")
    except ZoneInfoNotFoundError:
        raise HTTPException(status_code=422, detail="Company timezone is invalid") from None

router = APIRouter(prefix="/visitors", tags=["Visitors Management"])


def _validate_phone_contact(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Contact phone number cannot be empty")
    if not re.fullmatch(r"\+?[0-9 ()-]+", cleaned):
        raise ValueError("Contact phone number contains invalid characters")
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) < 7 or len(digits) > 15:
        raise ValueError("Contact phone number must contain between 7 and 15 digits")
    return cleaned


class VisitorBase(BaseModel):
    model_config = {"extra": "forbid", "str_strip_whitespace": True}


class VisitorCreate(VisitorBase):
    name: str = Field(min_length=1, max_length=200)
    contact: str = Field(min_length=3, max_length=30)
    purpose: str = Field(min_length=1, max_length=1000)
    host_employee_id: uuid.UUID
    scheduled_at: datetime
    organization: str | None = Field(default=None, max_length=200)
    vehicle_number: str | None = Field(default=None, max_length=50)
    id_proof_type: str | None = Field(default=None, max_length=50)
    id_proof_number: str | None = Field(default=None, max_length=100)

    @field_validator("contact")
    @classmethod
    def validate_contact(cls, v: str) -> str:
        return _validate_phone_contact(v)  # type: ignore[return-value]


class VisitorUpdate(VisitorBase):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    contact: str | None = Field(default=None, min_length=3, max_length=30)
    purpose: str | None = Field(default=None, min_length=1, max_length=1000)
    host_employee_id: uuid.UUID | None = None
    scheduled_at: datetime | None = None
    organization: str | None = Field(default=None, max_length=200)
    vehicle_number: str | None = Field(default=None, max_length=50)
    id_proof_type: str | None = Field(default=None, max_length=50)
    id_proof_number: str | None = Field(default=None, max_length=100)

    @field_validator("contact")
    @classmethod
    def validate_contact(cls, v: str | None) -> str | None:
        return _validate_phone_contact(v)


class VisitorResponse(VisitorBase):
    id: uuid.UUID
    company_id: uuid.UUID
    name: str
    contact: str
    purpose: str
    host_employee_id: uuid.UUID
    host_employee_name: str | None = None
    scheduled_at: datetime
    organization: str | None
    vehicle_number: str | None
    status: str  # scheduled, checked_in, checked_out, cancelled
    checked_in_at: datetime | None = None
    checked_out_at: datetime | None = None
    checked_in_by: uuid.UUID | None = None
    checked_out_by: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime


def _to_visitor_response(visitor: Visitor, host_employee_name: str | None = None) -> VisitorResponse:
    return VisitorResponse(
        id=visitor.id,
        company_id=visitor.company_id,
        name=visitor.name,
        contact=visitor.contact,
        purpose=visitor.purpose,
        host_employee_id=visitor.host_employee_id,
        host_employee_name=host_employee_name,
        scheduled_at=visitor.scheduled_at,
        organization=visitor.organization,
        vehicle_number=visitor.vehicle_number,
        status=visitor.status,
        checked_in_at=visitor.checked_in_at,
        checked_out_at=visitor.checked_out_at,
        checked_in_by=visitor.checked_in_by,
        checked_out_by=visitor.checked_out_by,
        created_at=visitor.created_at,
        updated_at=visitor.updated_at,
    )


class VisitorPage(BaseModel):
    items: list[VisitorResponse]
    total: int
    page: int
    limit: int
    pages: int
    has_next: bool
    has_previous: bool


class VisitorStatistics(BaseModel):
    total_visitors: int
    todays_visitors: int
    scheduled_visitors: int
    currently_checked_in: int
    checked_out_visitors: int
    cancelled_visitors: int
    average_completed_duration_seconds: float | None


class VisitorCheckInResponse(VisitorBase):
    id: uuid.UUID
    visitor_id: uuid.UUID
    visitor_name: str
    checked_in_at: datetime
    checked_in_by: uuid.UUID
    host_employee_name: str | None


async def _get_company_id(claims: dict) -> uuid.UUID:
    company_id_str = claims.get("company_id")
    if not company_id_str:
        raise HTTPException(status_code=403, detail="Company context missing")
    try:
        return uuid.UUID(str(company_id_str))
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid company context") from None


async def _get_user_id(claims: dict) -> uuid.UUID:
    user_id_str = claims.get("sub")
    if not user_id_str:
        raise HTTPException(status_code=401, detail="Invalid user claims")
    try:
        return uuid.UUID(str(user_id_str))
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid user claims") from None


from app.models.visitor import Visitor


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[VisitorPage],
    summary="List visitors with pagination and filters",
)
async def list_visitors(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    status_filter: str | None = Query(None, alias="status", description="Filter by status"),
    host_employee_id: uuid.UUID | None = Query(None, description="Filter by host employee"),
    date_from: date | None = Query(None, description="Filter from date (YYYY-MM-DD)"),
    date_to: date | None = Query(None, description="Filter to date (YYYY-MM-DD)"),
    search: str | None = Query(None, max_length=100, description="Search in name, contact, purpose"),
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[VisitorPage]:
    """List visitors with pagination and filters. Organization-scoped."""
    company_id = await _get_company_id(claims)
    scoped_host = await _visitor_access(claims, db, "read")
    if status_filter and status_filter not in VISIT_STATUSES:
        raise HTTPException(status_code=422, detail="Invalid visitor status")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must precede date_to")
    company_tz = await _company_timezone(db, company_id) if date_from or date_to else None

    stmt = select(Visitor).where(Visitor.company_id == company_id)
    if scoped_host is not None:
        stmt = stmt.where(Visitor.host_employee_id == scoped_host)

    if status_filter:
        stmt = stmt.where(Visitor.status == status_filter)
    if host_employee_id:
        stmt = stmt.where(Visitor.host_employee_id == host_employee_id)
    if date_from:
        stmt = stmt.where(Visitor.scheduled_at >= datetime.combine(date_from, time.min, tzinfo=company_tz).astimezone(timezone.utc))
    if date_to:
        if date_to < date.max:
            end_dt = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=company_tz).astimezone(timezone.utc)
            stmt = stmt.where(Visitor.scheduled_at < end_dt)
        else:
            end_dt = datetime.combine(date.max, time.max, tzinfo=company_tz).astimezone(timezone.utc)
            stmt = stmt.where(Visitor.scheduled_at <= end_dt)
    if search:
        escaped = search.replace("%", "\\%").replace("_", "\\_")
        term = f"%{escaped}%"
        stmt = stmt.where(
            Visitor.name.ilike(term) |
            Visitor.contact.ilike(term) |
            Visitor.purpose.ilike(term) |
            Visitor.organization.ilike(term)
        )

    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()

    stmt = stmt.order_by(desc(Visitor.scheduled_at), desc(Visitor.id)).offset((page - 1) * limit).limit(limit)
    result = await db.execute(stmt)
    visitors = result.scalars().all()

    # Get host employee names
    host_ids = {v.host_employee_id for v in visitors}
    host_names = {}
    if host_ids:
        from app.models.employee import Employee
        host_stmt = select(Employee).where(Employee.id.in_(host_ids), Employee.company_id == company_id)
        host_res = await db.execute(host_stmt)
        for h in host_res.scalars().all():
            host_names[h.id] = f"{h.first_name} {h.last_name}".strip()

    items = [_to_visitor_response(v, host_names.get(v.host_employee_id)) for v in visitors]

    pages = (total + limit - 1) // limit if limit > 0 else 1
    return APIResponse[VisitorPage](
        success=True,
        message="Visitors retrieved successfully.",
        data=VisitorPage(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=pages,
            has_next=page < pages,
            has_previous=page > 1,
        ),
        errors=None,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[VisitorResponse],
    summary="Register a new visitor",
)
async def create_visitor(
    payload: VisitorCreate,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[VisitorResponse]:
    """Register a new visitor. Requires host employee validation."""
    company_id = await _get_company_id(claims)
    user_id = await _get_user_id(claims)
    scoped_host = await _visitor_access(claims, db, "create")
    if scoped_host is not None and payload.host_employee_id != scoped_host:
        raise HTTPException(status_code=403, detail="Employees may register only their own visitors")
    if payload.scheduled_at.tzinfo is None or payload.scheduled_at.utcoffset() is None:
        raise HTTPException(status_code=422, detail="scheduled_at must include a timezone offset")
    if payload.id_proof_type or payload.id_proof_number:
        raise HTTPException(status_code=422, detail="Identity document collection is not enabled")

    request_hash = hashlib.sha256(
        json.dumps(payload.model_dump(mode="json"), sort_keys=True).encode("utf-8")
    ).hexdigest()
    normalized_key = idempotency_key.strip() if idempotency_key else None
    if normalized_key == "":
        raise HTTPException(status_code=422, detail="Idempotency-Key cannot be empty")

    if normalized_key:
        existing_idem = (await db.execute(
            select(VisitorIdempotencyKey).where(
                VisitorIdempotencyKey.company_id == company_id,
                VisitorIdempotencyKey.requester_id == user_id,
                VisitorIdempotencyKey.idempotency_key == normalized_key,
            )
        )).scalar_one_or_none()
        if existing_idem is not None:
            if existing_idem.request_hash != request_hash:
                raise HTTPException(status_code=409, detail="Idempotency-Key reused with different payload")
            if existing_idem.visitor_id is not None:
                existing_visitor = (await db.execute(
                    select(Visitor).where(Visitor.id == existing_idem.visitor_id, Visitor.company_id == company_id)
                )).scalar_one_or_none()
                if existing_visitor is not None:
                    host = (await db.execute(
                        select(Employee).where(Employee.id == existing_visitor.host_employee_id, Employee.company_id == company_id)
                    )).scalar_one_or_none()
                    host_name = f"{host.first_name} {host.last_name}".strip() if host else None
                    return APIResponse[VisitorResponse](
                        success=True,
                        message="Visitor registered successfully.",
                        data=_to_visitor_response(existing_visitor, host_name),
                        errors=None,
                    )

    # Validate host employee exists and belongs to company
    host = await _validate_host(db, company_id, payload.host_employee_id)

    visitor = Visitor(
        id=uuid.uuid4(),
        company_id=company_id,
        name=payload.name,
        contact=payload.contact,
        purpose=payload.purpose,
        host_employee_id=payload.host_employee_id,
        scheduled_at=payload.scheduled_at,
        organization=payload.organization,
        vehicle_number=payload.vehicle_number,
        id_proof_type=payload.id_proof_type,
        id_proof_number=payload.id_proof_number,
        status="scheduled",
    )
    db.add(visitor)
    if normalized_key:
        db.add(VisitorIdempotencyKey(
            id=uuid.uuid4(),
            company_id=company_id,
            requester_id=user_id,
            idempotency_key=normalized_key,
            request_hash=request_hash,
            visitor_id=visitor.id,
        ))
    db.add(create_audit_entry(
        action="VISITOR_REGISTERED",
        user_id=user_id,
        actor_id=str(user_id),
        company_id=company_id,
        entity_type="visitor",
        entity_id=str(visitor.id),
        details=f"Registered visitor for host {payload.host_employee_id}",
    ))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if normalized_key:
            existing_idem = (await db.execute(
                select(VisitorIdempotencyKey).where(
                    VisitorIdempotencyKey.company_id == company_id,
                    VisitorIdempotencyKey.requester_id == user_id,
                    VisitorIdempotencyKey.idempotency_key == normalized_key,
                )
            )).scalar_one_or_none()
            if existing_idem is not None:
                if existing_idem.request_hash != request_hash:
                    raise HTTPException(status_code=409, detail="Idempotency-Key reused with different payload") from None
                if existing_idem.visitor_id is not None:
                    existing_visitor = (await db.execute(
                        select(Visitor).where(Visitor.id == existing_idem.visitor_id, Visitor.company_id == company_id)
                    )).scalar_one_or_none()
                    if existing_visitor is not None:
                        host_name = f"{host.first_name} {host.last_name}".strip()
                        return APIResponse[VisitorResponse](
                            success=True,
                            message="Visitor registered successfully.",
                            data=_to_visitor_response(existing_visitor, host_name),
                            errors=None,
                        )
        raise
    await db.refresh(visitor)

    return APIResponse[VisitorResponse](
        success=True,
        message="Visitor registered successfully.",
        data=_to_visitor_response(visitor, f"{host.first_name} {host.last_name}".strip()),
        errors=None,
    )


@router.get(
    "/statistics",
    response_model=APIResponse[VisitorStatistics],
    summary="Tenant-scoped visitor statistics",
)
async def visitor_statistics(
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[VisitorStatistics]:
    company_id = await _get_company_id(claims)
    scoped_host = await _visitor_access(claims, db, "read")
    company_tz = await _company_timezone(db, company_id)
    today = datetime.now(company_tz).date()
    start = datetime.combine(today, time.min, tzinfo=company_tz).astimezone(timezone.utc)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=company_tz).astimezone(timezone.utc)
    filters = [Visitor.company_id == company_id]
    if scoped_host is not None:
        filters.append(Visitor.host_employee_id == scoped_host)
    row = (await db.execute(select(
        func.count(Visitor.id),
        func.count(Visitor.id).filter(Visitor.scheduled_at >= start, Visitor.scheduled_at < end),
        func.count(Visitor.id).filter(Visitor.status == "scheduled"),
        func.count(Visitor.id).filter(Visitor.status == "checked_in"),
        func.count(Visitor.id).filter(Visitor.status == "checked_out"),
        func.count(Visitor.id).filter(Visitor.status == "cancelled"),
        func.avg(func.extract("epoch", Visitor.checked_out_at - Visitor.checked_in_at)).filter(
            Visitor.status == "checked_out", Visitor.checked_in_at.is_not(None),
            Visitor.checked_out_at.is_not(None),
        ),
    ).where(*filters))).one()
    return APIResponse[VisitorStatistics](
        success=True, message="Visitor statistics retrieved successfully.",
        data=VisitorStatistics(
            total_visitors=row[0], todays_visitors=row[1], scheduled_visitors=row[2],
            currently_checked_in=row[3], checked_out_visitors=row[4],
            cancelled_visitors=row[5],
            average_completed_duration_seconds=float(row[6]) if row[6] is not None else None,
        ), errors=None,
    )


@router.get(
    "/export",
    status_code=status.HTTP_200_OK,
    summary="Export visitors as CSV",
)
async def export_visitors(
    status_filter: str | None = Query(None, alias="status", description="Filter by status"),
    host_employee_id: uuid.UUID | None = Query(None, description="Filter by host employee"),
    date_from: date | None = Query(None, description="Filter from date (YYYY-MM-DD)"),
    date_to: date | None = Query(None, description="Filter to date (YYYY-MM-DD)"),
    search: str | None = Query(None, max_length=100, description="Search in name, contact, purpose"),
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> Response:
    """Export tenant-scoped visitors to CSV. Restricted to HR/Admin or permitted roles."""
    import csv
    import io

    company_id = await _get_company_id(claims)
    scoped_host = await _visitor_access(claims, db, "read")
    if status_filter and status_filter not in VISIT_STATUSES:
        raise HTTPException(status_code=422, detail="Invalid visitor status")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must precede date_to")
    company_tz = await _company_timezone(db, company_id) if date_from or date_to else None

    stmt = select(Visitor).where(Visitor.company_id == company_id)
    if scoped_host is not None:
        stmt = stmt.where(Visitor.host_employee_id == scoped_host)
    if status_filter:
        stmt = stmt.where(Visitor.status == status_filter)
    if host_employee_id:
        stmt = stmt.where(Visitor.host_employee_id == host_employee_id)
    if date_from:
        stmt = stmt.where(Visitor.scheduled_at >= datetime.combine(date_from, time.min, tzinfo=company_tz).astimezone(timezone.utc))
    if date_to:
        if date_to < date.max:
            end_dt = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=company_tz).astimezone(timezone.utc)
            stmt = stmt.where(Visitor.scheduled_at < end_dt)
        else:
            end_dt = datetime.combine(date.max, time.max, tzinfo=company_tz).astimezone(timezone.utc)
            stmt = stmt.where(Visitor.scheduled_at <= end_dt)
    if search:
        escaped = search.replace("%", "\\%").replace("_", "\\_")
        term = f"%{escaped}%"
        stmt = stmt.where(
            Visitor.name.ilike(term) |
            Visitor.contact.ilike(term) |
            Visitor.purpose.ilike(term) |
            Visitor.organization.ilike(term)
        )

    visitors = (await db.execute(stmt.order_by(desc(Visitor.scheduled_at), desc(Visitor.id)).limit(5000))).scalars().all()
    host_ids = {v.host_employee_id for v in visitors}
    host_names: dict[uuid.UUID, str] = {}
    if host_ids:
        host_res = await db.execute(select(Employee).where(Employee.id.in_(host_ids), Employee.company_id == company_id))
        for h in host_res.scalars().all():
            host_names[h.id] = f"{h.first_name} {h.last_name}".strip()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Name", "Contact", "Organization", "Purpose", "Host Employee", "Status", "Scheduled At", "Checked In At", "Checked Out At"])
    for v in visitors:
        writer.writerow([
            str(v.id),
            v.name,
            v.contact,
            v.organization or "",
            v.purpose,
            host_names.get(v.host_employee_id, ""),
            v.status,
            v.scheduled_at.isoformat() if v.scheduled_at else "",
            v.checked_in_at.isoformat() if getattr(v, "checked_in_at", None) else "",
            v.checked_out_at.isoformat() if getattr(v, "checked_out_at", None) else "",
        ])

    filename = f"visitors_export_{date.today().isoformat()}.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "text/csv; charset=utf-8",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/{visitor_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[VisitorResponse],
    summary="Get visitor by ID",
)
async def get_visitor(
    visitor_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[VisitorResponse]:
    """Get visitor details by ID."""
    company_id = await _get_company_id(claims)
    scoped_host = await _visitor_access(claims, db, "read")

    stmt = select(Visitor).where(
        Visitor.id == visitor_id,
        Visitor.company_id == company_id,
    )
    if scoped_host is not None:
        stmt = stmt.where(Visitor.host_employee_id == scoped_host)
    result = await db.execute(stmt)
    visitor = result.scalar_one_or_none()
    if not visitor:
        raise HTTPException(status_code=404, detail="Visitor not found")

    # Get host name
    from app.models.employee import Employee
    host_stmt = select(Employee).where(Employee.id == visitor.host_employee_id, Employee.company_id == company_id)
    host_res = await db.execute(host_stmt)
    host = host_res.scalar_one_or_none()

    return APIResponse[VisitorResponse](
        success=True,
        message="Visitor retrieved successfully.",
        data=_to_visitor_response(visitor, f"{host.first_name} {host.last_name}".strip() if host else None),
        errors=None,
    )


@router.patch(
    "/{visitor_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[VisitorResponse],
    summary="Update visitor details",
)
async def update_visitor(
    visitor_id: uuid.UUID,
    payload: VisitorUpdate,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[VisitorResponse]:
    """Update visitor details (only scheduled visitors can be updated)."""
    company_id = await _get_company_id(claims)
    user_id = await _get_user_id(claims)
    scoped_host = await _visitor_access(claims, db, "update")

    stmt = select(Visitor).where(
        Visitor.id == visitor_id,
        Visitor.company_id == company_id,
    ).with_for_update()
    if scoped_host is not None:
        stmt = stmt.where(Visitor.host_employee_id == scoped_host)
    result = await db.execute(stmt)
    visitor = result.scalar_one_or_none()
    if not visitor:
        raise HTTPException(status_code=404, detail="Visitor not found")

    if visitor.status != "scheduled":
        raise HTTPException(status_code=409, detail="Only scheduled visitors can be updated")

    changes = payload.model_dump(exclude_unset=True)
    non_nullable_fields = ("name", "contact", "purpose", "host_employee_id", "scheduled_at")
    for field_name in non_nullable_fields:
        if field_name in changes and changes[field_name] is None:
            raise HTTPException(status_code=422, detail=f"{field_name} cannot be null")
    if changes.get("id_proof_type") or changes.get("id_proof_number"):
        raise HTTPException(status_code=422, detail="Identity document collection is not enabled")
    if "scheduled_at" in changes and (changes["scheduled_at"] is None or changes["scheduled_at"].tzinfo is None or changes["scheduled_at"].utcoffset() is None):
        raise HTTPException(status_code=422, detail="scheduled_at must include a timezone offset")
    if "host_employee_id" in changes and scoped_host is not None and changes["host_employee_id"] != scoped_host:
        raise HTTPException(status_code=403, detail="Employees may update only their own visitors")
    if "host_employee_id" in changes:
        await _validate_host(db, company_id, changes["host_employee_id"])

    for key, value in changes.items():
        setattr(visitor, key, value)

    visitor.updated_at = datetime.now(timezone.utc)
    db.add(create_audit_entry(
        action="VISITOR_UPDATED",
        user_id=user_id,
        actor_id=str(user_id),
        company_id=company_id,
        entity_type="visitor",
        entity_id=str(visitor.id),
        details=f"Updated fields: {', '.join(sorted(changes.keys()))}" if changes else "No-op update",
    ))
    await db.commit()
    await db.refresh(visitor)

    # Get host name
    from app.models.employee import Employee
    host_stmt = select(Employee).where(Employee.id == visitor.host_employee_id, Employee.company_id == company_id)
    host_res = await db.execute(host_stmt)
    host = host_res.scalar_one_or_none()

    return APIResponse[VisitorResponse](
        success=True,
        message="Visitor updated successfully.",
        data=_to_visitor_response(visitor, f"{host.first_name} {host.last_name}".strip() if host else None),
        errors=None,
    )


@router.delete(
    "/{visitor_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Cancel/Delete a visitor",
)
async def delete_visitor(
    visitor_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> Response:
    """Cancel a scheduled visitor without destroying visit history."""
    company_id = await _get_company_id(claims)
    user_id = await _get_user_id(claims)
    scoped_host = await _visitor_access(claims, db, "cancel")

    stmt = select(Visitor).where(
        Visitor.id == visitor_id,
        Visitor.company_id == company_id,
    ).with_for_update()
    if scoped_host is not None:
        stmt = stmt.where(Visitor.host_employee_id == scoped_host)
    result = await db.execute(stmt)
    visitor = result.scalar_one_or_none()
    if not visitor:
        raise HTTPException(status_code=404, detail="Visitor not found")

    if visitor.status != "scheduled":
        raise HTTPException(status_code=409, detail="Only scheduled visits can be cancelled")

    visitor.status = "cancelled"
    visitor.updated_at = datetime.now(timezone.utc)
    db.add(create_audit_entry(
        action="VISITOR_CANCELLED",
        user_id=user_id,
        actor_id=str(user_id),
        company_id=company_id,
        entity_type="visitor",
        entity_id=str(visitor.id),
        details="Visitor visit cancelled",
    ))
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{visitor_id}/check-in",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[VisitorCheckInResponse],
    summary="Check in a visitor",
)
async def check_in_visitor(
    visitor_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[VisitorCheckInResponse]:
    """Check in a scheduled visitor."""
    company_id = await _get_company_id(claims)
    user_id = await _get_user_id(claims)
    await _visitor_access(claims, db, "check_in")

    stmt = select(Visitor).where(
        Visitor.id == visitor_id,
        Visitor.company_id == company_id,
    ).with_for_update()
    result = await db.execute(stmt)
    visitor = result.scalar_one_or_none()
    if not visitor:
        raise HTTPException(status_code=404, detail="Visitor not found")

    if visitor.status != "scheduled":
        raise HTTPException(status_code=409, detail=f"Visitor cannot be checked in (current status: {visitor.status})")
    await _validate_host(db, company_id, visitor.host_employee_id)

    visitor.status = "checked_in"
    visitor.checked_in_at = datetime.now(timezone.utc)
    visitor.checked_in_by = user_id
    visitor.updated_at = datetime.now(timezone.utc)
    db.add(create_audit_entry(
        action="VISITOR_CHECKED_IN",
        user_id=user_id,
        actor_id=str(user_id),
        company_id=company_id,
        entity_type="visitor",
        entity_id=str(visitor.id),
        details="Visitor checked in",
    ))
    await db.commit()
    await db.refresh(visitor)

    # Get host name
    from app.models.employee import Employee
    host_stmt = select(Employee).where(Employee.id == visitor.host_employee_id, Employee.company_id == company_id)
    host_res = await db.execute(host_stmt)
    host = host_res.scalar_one_or_none()

    return APIResponse[VisitorCheckInResponse](
        success=True,
        message="Visitor checked in successfully.",
        data=VisitorCheckInResponse(
            id=visitor.id,
            visitor_id=visitor.id,
            visitor_name=visitor.name,
            checked_in_at=visitor.checked_in_at,
            checked_in_by=user_id,
            host_employee_name=f"{host.first_name} {host.last_name}".strip() if host else None,
        ),
        errors=None,
    )


@router.post(
    "/{visitor_id}/check-out",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[VisitorResponse],
    summary="Check out a visitor",
)
async def check_out_visitor(
    visitor_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[VisitorResponse]:
    """Check out a checked-in visitor."""
    company_id = await _get_company_id(claims)
    user_id = await _get_user_id(claims)
    await _visitor_access(claims, db, "check_out")

    stmt = select(Visitor).where(
        Visitor.id == visitor_id,
        Visitor.company_id == company_id,
    ).with_for_update()
    result = await db.execute(stmt)
    visitor = result.scalar_one_or_none()
    if not visitor:
        raise HTTPException(status_code=404, detail="Visitor not found")

    if visitor.status != "checked_in":
        raise HTTPException(status_code=409, detail=f"Visitor cannot be checked out (current status: {visitor.status})")

    visitor.status = "checked_out"
    visitor.checked_out_at = datetime.now(timezone.utc)
    visitor.checked_out_by = user_id
    visitor.updated_at = datetime.now(timezone.utc)
    db.add(create_audit_entry(
        action="VISITOR_CHECKED_OUT",
        user_id=user_id,
        actor_id=str(user_id),
        company_id=company_id,
        entity_type="visitor",
        entity_id=str(visitor.id),
        details="Visitor checked out",
    ))
    await db.commit()
    await db.refresh(visitor)

    # Get host name
    from app.models.employee import Employee
    host_stmt = select(Employee).where(Employee.id == visitor.host_employee_id, Employee.company_id == company_id)
    host_res = await db.execute(host_stmt)
    host = host_res.scalar_one_or_none()

    return APIResponse[VisitorResponse](
        success=True,
        message="Visitor checked out successfully.",
        data=_to_visitor_response(visitor, f"{host.first_name} {host.last_name}".strip() if host else None),
        errors=None,
    )
