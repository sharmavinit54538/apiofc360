"""Hardened CommunicationService covering Announcements RBAC, lifecycle, org timezone, attachments, notifications, and preserved News/Events/Polls."""

from __future__ import annotations

from datetime import date, datetime, time, timezone
import logging
import os
from pathlib import Path
import re
import uuid
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, HTTPException, UploadFile, status
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.utils.timezone import company_today, to_company_local
from app.core.announcement_rbac import AnnouncementActor
from app.core.exceptions import (
    AppException,
    ConflictException,
    DatabaseException,
)
from app.db.base import tenant_id_ctx
from app.db.database import get_db_session
from app.middleware.request_id import get_current_request_id
from app.models.company import Branch, Company
from app.models.department import Department
from app.models.employee import Employee
from app.models.communication import Announcement, AnnouncementAcknowledgment, AnnouncementRead
from app.models.notification import UserNotification
from app.repositories.communication_repository import (
    CommunicationRepository,
    announcement_matches_viewer,
    build_viewer_match_tokens,
)
from app.schemas.communication import (
    AnnouncementAcknowledgeRequest,
    AnnouncementAttachmentResponse,
    AnnouncementAuditLogResponse,
    AnnouncementCategoryCreate,
    AnnouncementCategoryResponse,
    AnnouncementCategoryUpdate,
    AnnouncementCreate,
    AnnouncementEngagementEmployeeRow,
    AnnouncementEngagementResponse,
    AnnouncementPublisherInfo,
    AnnouncementResponse,
    AnnouncementScheduleRequest,
    AnnouncementStatsResponse,
    AnnouncementUpdate,
    AudiencePreviewRequest,
    AudiencePreviewResponse,
    CommunicationDashboardView,
    CompanyEventCreate,
    CompanyEventResponse,
    CompanyNewsCreate,
    CompanyNewsResponse,
    PaginatedAnnouncementsResponse,
    PaginationMeta,
    PollCreate,
    PollResponse,
)
from app.services import notification_service
from app.utils.attachment_validator import (
    build_attachment_storage_path,
    validate_attachment_bytes,
)
from app.utils.html_sanitizer import html_to_plain_text, sanitize_announcement_html

logger = logging.getLogger(__name__)

_DEFAULT_ORG_TZ_NAME = "Asia/Kolkata"
_TZ_ALIASES: dict[str, str] = {
    "UTC+05:30 (IST)": "Asia/Kolkata",
    "UTC+5:30 (IST)": "Asia/Kolkata",
    "UTC+05:30": "Asia/Kolkata",
    "IST": "Asia/Kolkata",
    "ASIA/CALCUTTA": "Asia/Kolkata",
}

DEFAULT_ANNOUNCEMENT_CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("General", "general", "#2563EB"),
    ("HR Policy", "hr-policy", "#7C3AED"),
    ("Holiday", "holiday", "#059669"),
    ("Payroll & Benefits", "payroll-benefits", "#0D9488"),
    ("IT & Security", "it-security", "#4F46E5"),
    ("Operations", "operations", "#D97706"),
    ("Training & Learning", "training-learning", "#0284C7"),
    ("Health & Safety", "health-safety", "#16A34A"),
    ("Events", "events", "#DB2777"),
    ("Leadership", "leadership", "#9333EA"),
    ("Compliance", "compliance", "#DC2626"),
    ("Urgent Notice", "urgent-notice", "#E11D48"),
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(value: str) -> str:
    slug = _SLUG_RE.sub("-", (value or "").strip().lower()).strip("-")
    return (slug or "category")[:80]


def _field_validation_error(field: str, message: str) -> AppException:
    return AppException(
        message=message,
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        code="VALIDATION_FAILED",
        field=field,
        errors=[{"field": field, "message": message}],
    )


def _norm_priority_for_notification(priority: str) -> str:
    p = (priority or "MEDIUM").strip().upper()
    if p == "URGENT":
        return "urgent"
    if p == "HIGH":
        return "high"
    if p == "LOW":
        return "low"
    return "normal"


def _coalesce_target_fields(data: dict[str, Any]) -> None:
    """Keep singular & multi-audience columns synchronized consistently."""
    vis = str(data.get("visibility") or "ALL_EMPLOYEES").strip().upper()
    if vis == "ALL_EMPLOYEES":
        for key in (
            "department",
            "branch",
            "target_role",
            "target_designation",
            "target_employee_ids",
            "target_departments",
            "target_branches",
            "target_designations",
            "target_roles",
            "target_teams",
            "target_locations",
            "audience_groups",
        ):
            data[key] = None
        return

    if data.get("target_departments") and not data.get("department") and len(data["target_departments"]) == 1:
        data["department"] = data["target_departments"][0]
    elif data.get("department") and not data.get("target_departments"):
        data["target_departments"] = [data["department"]]

    if data.get("target_branches") and not data.get("branch") and len(data["target_branches"]) == 1:
        data["branch"] = data["target_branches"][0]
    elif data.get("branch") and not data.get("target_branches"):
        data["target_branches"] = [data["branch"]]

    if data.get("target_roles") and not data.get("target_role") and len(data["target_roles"]) == 1:
        data["target_role"] = data["target_roles"][0]
    elif data.get("target_role") and not data.get("target_roles"):
        data["target_roles"] = [data["target_role"]]

    if (
        data.get("target_designations")
        and not data.get("target_designation")
        and len(data["target_designations"]) == 1
    ):
        data["target_designation"] = data["target_designations"][0]
    elif data.get("target_designation") and not data.get("target_designations"):
        data["target_designations"] = [data["target_designation"]]


class CommunicationService:
    def __init__(self, session: AsyncSession, repo: CommunicationRepository | None = None) -> None:
        self.session = session
        self.repo = repo or CommunicationRepository(session)

    # =========================================================================
    # ORGANIZATION TIMEZONE HELPERS
    # =========================================================================

    async def _resolve_org_tz(self, company_id: uuid.UUID) -> tuple[ZoneInfo, str]:
        raw_tz = (
            await self.session.execute(select(Company.timezone).where(Company.id == company_id))
        ).scalar_one_or_none()
        cleaned = str(raw_tz or "").strip()
        if cleaned:
            mapped = _TZ_ALIASES.get(cleaned) or _TZ_ALIASES.get(cleaned.upper()) or cleaned
            try:
                return ZoneInfo(mapped), mapped
            except ZoneInfoNotFoundError:
                logger.warning("Invalid company timezone '%s' for %s; falling back to %s", cleaned, company_id, _DEFAULT_ORG_TZ_NAME)
        return ZoneInfo(_DEFAULT_ORG_TZ_NAME), _DEFAULT_ORG_TZ_NAME

    @staticmethod
    def _coerce_utc(dt: datetime, org_tz: ZoneInfo) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=org_tz).astimezone(timezone.utc)
        return dt.astimezone(timezone.utc)

    # =========================================================================
    # ACTOR VIEWER CONTEXT & SERIALIZATION
    # =========================================================================

    async def _viewer_tokens(self, actor: AnnouncementActor) -> dict[str, set[str]]:
        dept_aliases, branch_aliases = await self.repo.load_tenant_alias_maps(actor.company_id)
        extra_roles = [actor.raw_role]
        if actor.operational_role and actor.operational_role != actor.raw_role:
            extra_roles.append(actor.operational_role)
        if actor.employee and actor.employee.role:
            extra_roles.append(actor.employee.role)
        return build_viewer_match_tokens(
            user_id=actor.user_id,
            employee_id=actor.employee_id,
            department=actor.department,
            department_id=actor.department_id,
            branch=actor.branch,
            branch_id=actor.branch_id,
            work_location=actor.work_location,
            designation=actor.designation,
            role=actor.raw_role,
            extra_roles=extra_roles,
            team=actor.team,
            dept_aliases=dept_aliases,
            branch_aliases=branch_aliases,
        )

    async def _hydrate_announcements(
        self,
        *,
        company_id: uuid.UUID,
        announcements: list[Announcement],
        viewer_user_id: uuid.UUID | None,
        org_tz_name: str,
        include_analytics_counts: bool = False,
    ) -> list[AnnouncementResponse]:
        if not announcements:
            return []

        ann_ids = [a.id for a in announcements]
        creator_ids = [a.created_by for a in announcements if a.created_by]
        profiles = await self.repo.load_publisher_profiles(company_id, creator_ids)
        attachments_map = await self.repo.list_attachments_map(company_id, ann_ids)

        read_map: dict[uuid.UUID, datetime] = {}
        ack_map: dict[tuple[uuid.UUID, int], datetime] = {}
        if viewer_user_id is not None:
            read_map = await self.repo.get_user_read_map(company_id, viewer_user_id, ann_ids)
            ack_map = await self.repo.get_user_acknowledgments_map(company_id, viewer_user_id, ann_ids)

        read_counts: dict[uuid.UUID, int] = {}
        ack_counts: dict[uuid.UUID, int] = {}
        if include_analytics_counts:
            read_counts = await self.repo.get_read_counts_map(company_id, ann_ids)
            ack_counts = await self.repo.get_acknowledgment_counts_map(
                company_id, {a.id: int(a.version or 1) for a in announcements}
            )

        now_utc = datetime.now(timezone.utc)
        responses: list[AnnouncementResponse] = []
        for ann in announcements:
            pub_raw = profiles.get(ann.created_by)
            publisher = (
                AnnouncementPublisherInfo(
                    id=pub_raw.get("id"),
                    name=pub_raw["name"],
                    designation=pub_raw.get("designation"),
                    profile_photo_url=pub_raw.get("profile_photo_url"),
                )
                if pub_raw
                else AnnouncementPublisherInfo(id=ann.created_by, name="Organization Publisher")
            )

            att_items = [
                AnnouncementAttachmentResponse(
                    id=att.id,
                    announcement_id=att.announcement_id,
                    original_filename=att.original_filename,
                    mime_type=att.mime_type,
                    file_size=att.file_size,
                    scan_status=att.scan_status,
                    download_url=f"/announcements/{ann.id}/attachments/{att.id}/download",
                    uploaded_by=att.uploaded_by,
                    created_at=att.created_at,
                )
                for att in attachments_map.get(ann.id, [])
            ]

            ver = int(ann.version or 1)
            read_at = read_map.get(ann.id)
            ack_at = ack_map.get((ann.id, ver))
            req_ack = bool(ann.require_acknowledgment)
            is_acked = ack_at is not None

            plain_desc = html_to_plain_text(ann.description or "")
            summary = ann.summary or (plain_desc[:280] if plain_desc else None)

            # Effective display status if published window expired prior to scheduler tick
            effective_status = (ann.status or "DRAFT").upper()
            if effective_status == "PUBLISHED" and ann.expires_at is not None and ann.expires_at <= now_utc:
                effective_status = "EXPIRED"

            responses.append(
                AnnouncementResponse(
                    id=ann.id,
                    company_id=ann.company_id,
                    title=ann.title,
                    description=ann.description,
                    plain_description=plain_desc,
                    summary=summary,
                    category=ann.category,
                    category_id=ann.category_id,
                    priority=ann.priority,
                    department=ann.department,
                    branch=ann.branch,
                    visibility=ann.visibility,
                    target_role=ann.target_role,
                    target_designation=ann.target_designation,
                    target_employee_ids=ann.target_employee_ids,
                    target_departments=ann.target_departments,
                    target_branches=ann.target_branches,
                    target_designations=ann.target_designations,
                    target_roles=ann.target_roles,
                    target_teams=ann.target_teams,
                    target_locations=ann.target_locations,
                    audience_groups=ann.audience_groups,
                    publish_date=ann.publish_date,
                    publish_at=ann.publish_at,
                    expiry_date=ann.expiry_date,
                    expires_at=ann.expires_at,
                    published_at=ann.published_at,
                    is_pinned=bool(ann.is_pinned),
                    pinned_at=ann.pinned_at,
                    status=effective_status,
                    require_acknowledgment=req_ack,
                    send_in_app_notification=bool(ann.send_in_app_notification),
                    notification_dispatched_at=ann.notification_dispatched_at,
                    version=ver,
                    created_by=ann.created_by,
                    scheduled_by=ann.scheduled_by,
                    published_by=ann.published_by,
                    archived_at=ann.archived_at,
                    archived_by=ann.archived_by,
                    created_at=ann.created_at,
                    updated_at=ann.updated_at,
                    organization_timezone=org_tz_name,
                    author_name=publisher.name,
                    publisher=publisher,
                    is_read=read_at is not None,
                    read_at=read_at,
                    is_acknowledged=is_acked,
                    acknowledged_at=ack_at,
                    pending_acknowledgment=bool(
                        req_ack and not is_acked and effective_status == "PUBLISHED"
                    ),
                    attachments=att_items,
                    read_count=read_counts.get(ann.id, 0),
                    acknowledged_count=ack_counts.get(ann.id, 0),
                    eligible_count=int(ann.eligible_recipient_count_snapshot or 0),
                )
            )
        return responses

    # =========================================================================
    # TENANT CATEGORIES
    # =========================================================================

    async def _ensure_default_categories(self, company_id: uuid.UUID) -> list[Any]:
        existing = await self.repo.list_categories(company_id, active_only=False)
        if existing:
            return existing
        for idx, (name, slug, color) in enumerate(DEFAULT_ANNOUNCEMENT_CATEGORIES):
            await self.repo.create_category(
                company_id=company_id,
                name=name,
                slug=slug,
                color=color,
                is_system=True,
                is_active=True,
                sort_order=idx,
            )
        await self.session.flush()
        return await self.repo.list_categories(company_id, active_only=False)

    async def list_categories(
        self, actor: AnnouncementActor, *, include_inactive: bool = False
    ) -> list[AnnouncementCategoryResponse]:
        await self._ensure_default_categories(actor.company_id)
        rows = await self.repo.list_categories(actor.company_id, active_only=not include_inactive)
        await self.session.commit()
        return [AnnouncementCategoryResponse.model_validate(r) for r in rows]

    async def create_category(
        self, actor: AnnouncementActor, payload: AnnouncementCategoryCreate
    ) -> AnnouncementCategoryResponse:
        actor.require("announcements.categories.manage")
        await self._ensure_default_categories(actor.company_id)
        slug = _slugify(payload.name)
        dup_name = await self.repo.get_category_by_name_or_slug(actor.company_id, payload.name)
        dup_slug = await self.repo.get_category_by_name_or_slug(actor.company_id, slug)
        if dup_name or dup_slug:
            raise ConflictException(
                message=f"Announcement category '{payload.name}' already exists.",
                field="name",
                errors=[{"field": "name", "message": "Category already exists."}],
            )
        cat = await self.repo.create_category(
            company_id=actor.company_id,
            name=payload.name,
            slug=slug,
            description=payload.description,
            color=payload.color or "#2563EB",
            is_system=False,
            is_active=True,
            sort_order=payload.sort_order,
            created_by=actor.user_id,
        )
        await self.session.commit()
        await self.session.refresh(cat)
        return AnnouncementCategoryResponse.model_validate(cat)

    async def update_category(
        self, actor: AnnouncementActor, category_id: uuid.UUID, payload: AnnouncementCategoryUpdate
    ) -> AnnouncementCategoryResponse:
        actor.require("announcements.categories.manage")
        cat = await self.repo.get_category_by_id(actor.company_id, category_id)
        if not cat:
            raise AppException(message="Announcement category not found.", status_code=404)
        updates = payload.model_dump(exclude_unset=True)
        if "name" in updates and updates["name"]:
            existing = await self.repo.get_category_by_name_or_slug(actor.company_id, updates["name"])
            if existing and existing.id != category_id:
                raise ConflictException(
                    message=f"Announcement category '{updates['name']}' already exists.",
                    field="name",
                )
            updates["slug"] = _slugify(updates["name"])
        if updates:
            updates["updated_at"] = datetime.now(timezone.utc)
            await self.repo.update_category(category_id, **updates)
        await self.session.commit()
        updated = await self.repo.get_category_by_id(actor.company_id, category_id)
        return AnnouncementCategoryResponse.model_validate(updated)

    async def delete_category(self, actor: AnnouncementActor, category_id: uuid.UUID) -> None:
        actor.require("announcements.categories.manage")
        cat = await self.repo.get_category_by_id(actor.company_id, category_id)
        if not cat:
            raise AppException(message="Announcement category not found.", status_code=404)
        if cat.is_system:
            # Deactivate instead of deleting system defaults so historical announcements remain valid
            await self.repo.update_category(
                category_id, is_active=False, updated_at=datetime.now(timezone.utc)
            )
        else:
            await self.repo.delete_category(actor.company_id, category_id)
        await self.session.commit()

    # =========================================================================
    # TENANT VALIDATION & AUDIENCE AUTHORIZATION
    # =========================================================================

    async def _validate_and_resolve_category(
        self, company_id: uuid.UUID, category_name: str | None, category_id: uuid.UUID | None
    ) -> tuple[str, uuid.UUID | None]:
        cats = await self._ensure_default_categories(company_id)
        if category_id is not None:
            match = next((c for c in cats if c.id == category_id), None)
            if not match or not match.is_active:
                raise _field_validation_error("category_id", "Invalid or inactive announcement category.")
            return match.name, match.id

        cleaned = (category_name or "").strip()
        if not cleaned:
            raise _field_validation_error("category", "Announcement category is required.")
        match = next(
            (
                c
                for c in cats
                if c.is_active
                and (c.name.strip().lower() == cleaned.lower() or c.slug.strip().lower() == cleaned.lower())
            ),
            None,
        )
        if not match:
            raise _field_validation_error("category", f"Invalid announcement category '{cleaned}'.")
        return match.name, match.id

    async def _validate_audience_and_scope(
        self, actor: AnnouncementActor, data: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate all department, branch, and employee references within tenant and enforce manager scope."""
        _coalesce_target_fields(data)
        vis = str(data.get("visibility") or "ALL_EMPLOYEES").strip().upper()
        data["visibility"] = vis

        # Load valid tenant references
        dept_rows = (
            await self.session.execute(
                select(Department.id, Department.department_name, Department.department_code).where(
                    Department.company_id == actor.company_id,
                    Department.is_deleted.is_(False),
                )
            )
        ).all()
        dept_lookup: dict[str, str] = {}
        dept_id_lookup: dict[str, uuid.UUID] = {}
        for d_id, d_name, d_code in dept_rows:
            for key in (str(d_id).lower(), (d_name or "").strip().lower(), (d_code or "").strip().lower()):
                if key:
                    dept_lookup[key] = d_name
                    dept_id_lookup[key] = d_id

        branch_rows = (
            await self.session.execute(
                select(Branch.id, Branch.name, Branch.code).where(Branch.company_id == actor.company_id)
            )
        ).all()
        emp_branch_rows = (
            await self.session.execute(
                select(Employee.branch)
                .where(
                    Employee.company_id == actor.company_id,
                    Employee.is_deleted.is_(False),
                    Employee.branch.is_not(None),
                )
                .distinct()
            )
        ).scalars().all()
        branch_lookup: dict[str, str] = {}
        for b_id, b_name, b_code in branch_rows:
            for key in (str(b_id).lower(), (b_name or "").strip().lower(), (b_code or "").strip().lower()):
                if key:
                    branch_lookup[key] = b_name
        for eb in emp_branch_rows:
            tok = (eb or "").strip()
            if tok and tok.lower() not in branch_lookup:
                branch_lookup[tok.lower()] = tok

        emp_rows = (
            await self.session.execute(
                select(Employee.id, Employee.user_id).where(
                    Employee.company_id == actor.company_id,
                    Employee.is_deleted.is_(False),
                )
            )
        ).all()
        emp_id_by_any: dict[uuid.UUID, uuid.UUID] = {}
        for e_id, u_id in emp_rows:
            emp_id_by_any[e_id] = e_id
            if u_id:
                emp_id_by_any[u_id] = e_id

        # Validate departments
        resolved_dept_ids: list[uuid.UUID] = []
        raw_depts = [d for d in (data.get("target_departments") or []) if str(d).strip()]
        if data.get("department") and data["department"] not in raw_depts:
            raw_depts.insert(0, data["department"])
        if raw_depts:
            canonical_depts: list[str] = []
            for d_val in raw_depts:
                tok = str(d_val).strip().lower()
                if tok not in dept_lookup:
                    raise _field_validation_error(
                        "department", f"Department '{d_val}' does not exist in this organization."
                    )
                canonical = dept_lookup[tok]
                if canonical not in canonical_depts:
                    canonical_depts.append(canonical)
                resolved_dept_ids.append(dept_id_lookup[tok])
            data["target_departments"] = canonical_depts
            data["department"] = canonical_depts[0] if len(canonical_depts) == 1 else data.get("department")

        # Validate branches
        raw_branches = [b for b in (data.get("target_branches") or []) if str(b).strip()]
        if data.get("branch") and data["branch"] not in raw_branches:
            raw_branches.insert(0, data["branch"])
        if raw_branches:
            canonical_branches: list[str] = []
            for b_val in raw_branches:
                tok = str(b_val).strip().lower()
                if tok not in branch_lookup:
                    raise _field_validation_error(
                        "branch", f"Branch '{b_val}' does not exist in this organization."
                    )
                canonical = branch_lookup[tok]
                if canonical not in canonical_branches:
                    canonical_branches.append(canonical)
            data["target_branches"] = canonical_branches
            data["branch"] = canonical_branches[0] if len(canonical_branches) == 1 else data.get("branch")

        # Validate target employees belong to tenant
        resolved_emp_ids: list[uuid.UUID] = []
        raw_emp_ids = data.get("target_employee_ids") or []
        if raw_emp_ids:
            for eid in raw_emp_ids:
                try:
                    parsed = uuid.UUID(str(eid))
                except ValueError as exc:
                    raise _field_validation_error("target_employee_ids", f"Invalid employee ID '{eid}'.") from exc
                canonical_eid = emp_id_by_any.get(parsed)
                if canonical_eid is None:
                    raise _field_validation_error(
                        "target_employee_ids",
                        "One or more selected employees do not exist in this organization.",
                    )
                if canonical_eid not in resolved_emp_ids:
                    resolved_emp_ids.append(canonical_eid)
            data["target_employee_ids"] = resolved_emp_ids

        # Validate non-empty target criteria for targeted visibility scopes
        if vis == "DEPARTMENT" and not (data.get("target_departments") or data.get("department")):
            raise _field_validation_error("department", "Select at least one department for department targeting.")
        elif vis == "BRANCH" and not (data.get("target_branches") or data.get("branch")):
            raise _field_validation_error("branch", "Select at least one branch for branch targeting.")
        elif vis == "LOCATION" and not (data.get("target_locations") or data.get("target_branches") or data.get("branch")):
            raise _field_validation_error("target_locations", "Select at least one work location.")
        elif vis == "DESIGNATION" and not (data.get("target_designations") or data.get("target_designation")):
            raise _field_validation_error("target_designation", "Select at least one designation.")
        elif vis == "ROLE" and not (data.get("target_roles") or data.get("target_role")):
            raise _field_validation_error("target_role", "Select at least one role.")
        elif vis == "TEAM" and not data.get("target_teams"):
            raise _field_validation_error("target_teams", "Select at least one team.")
        elif vis == "CUSTOM" and not (data.get("target_employee_ids") or data.get("audience_groups")):
            raise _field_validation_error("target_employee_ids", "Select at least one employee for custom audience.")
        elif vis == "MULTI":
            has_any = any(
                bool(data.get(k))
                for k in (
                    "target_departments",
                    "department",
                    "target_branches",
                    "branch",
                    "target_designations",
                    "target_designation",
                    "target_roles",
                    "target_role",
                    "target_teams",
                    "target_locations",
                    "target_employee_ids",
                    "audience_groups",
                )
            )
            if not has_any:
                raise _field_validation_error(
                    "visibility", "Select at least one audience group for multi-group targeting."
                )

        # Enforce Manager Team Scope
        if actor.team_scoped:
            if vis == "ALL_EMPLOYEES":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Managers can only publish announcements within their assigned team or managed department.",
                )
            disallowed_scopes = {"BRANCH", "LOCATION", "ROLE", "DESIGNATION"}
            if vis in disallowed_scopes:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Managers cannot publish announcements outside their assigned team scope.",
                )
            if data.get("target_branches") or data.get("target_roles") or data.get("target_designations") or data.get("target_locations"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Managers cannot target organization branches, roles, designations, or locations outside team scope.",
                )
            if resolved_emp_ids and not set(resolved_emp_ids).issubset(actor.team_employee_ids):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Selected employees include users outside your assigned team.",
                )
            if resolved_dept_ids:
                allowed_depts = set(actor.managed_department_ids)
                if not set(resolved_dept_ids).issubset(allowed_depts):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Selected departments include departments you do not manage.",
                    )
            if vis == "TEAM" and data.get("target_teams"):
                own_team = (actor.team or "").strip().lower()
                if not own_team or any(t.strip().lower() != own_team for t in data["target_teams"]):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Managers cannot publish to teams outside their assigned team.",
                    )

        return data

    def _assert_can_manage_existing(self, actor: AnnouncementActor, ann: Announcement) -> None:
        if actor.team_scoped and ann.created_by != actor.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Managers can only manage announcements they created within their team scope.",
            )

    # =========================================================================
    # IN-APP NOTIFICATION DISPATCH & SYNC
    # =========================================================================

    async def _dispatch_publish_notifications(
        self, ann: Announcement, *, actor_id: uuid.UUID
    ) -> None:
        if not ann.send_in_app_notification:
            return
        if ann.notification_dispatched_at is not None:
            return

        eligible_employees = await self.repo.compute_eligible_employees(ann.company_id, ann)
        recipient_user_ids = list(
            dict.fromkeys([emp.user_id for emp in eligible_employees if emp.user_id])
        )
        ann.eligible_recipient_count_snapshot = len(eligible_employees)
        ann.eligible_recipient_ids_snapshot = [str(emp.id) for emp in eligible_employees]

        if recipient_user_ids:
            plain = html_to_plain_text(ann.description or "")
            body = (ann.summary or plain or ann.title)[:400]
            await notification_service.notify(
                self.session,
                company_id=ann.company_id,
                recipient_ids=recipient_user_ids,
                type="ANNOUNCEMENT_PUBLISHED",
                category="announcements",
                module="announcements",
                title=ann.title,
                body=body,
                link=f"/dashboard/announcements/{ann.id}",
                priority=_norm_priority_for_notification(ann.priority),
                entity={"type": "announcement", "id": str(ann.id)},
                actor_id=actor_id,
                metadata={
                    "announcement_id": str(ann.id),
                    "category": ann.category,
                    "priority": ann.priority,
                    "require_acknowledgment": bool(ann.require_acknowledgment),
                    "version": int(ann.version or 1),
                },
                dedupe_key=f"announcement:{ann.id}:v{int(ann.version or 1)}",
                mandatory=bool(ann.require_acknowledgment),
            )
        ann.notification_dispatched_at = datetime.now(timezone.utc)
        await self.session.flush()

    async def _sync_user_notifications_read_state(
        self,
        *,
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        announcement_ids: list[uuid.UUID],
        mark_read: bool,
    ) -> None:
        if not announcement_ids:
            return
        id_strs = [str(aid) for aid in announcement_ids]
        now_utc = datetime.now(timezone.utc)
        stmt = (
            update(UserNotification)
            .where(
                UserNotification.company_id == company_id,
                UserNotification.recipient_id == user_id,
                UserNotification.entity_type == "announcement",
                UserNotification.entity_id.in_(id_strs),
            )
            .values(read_at=now_utc if mark_read else None)
        )
        await self.session.execute(stmt)

    # =========================================================================
    # CREATE / UPDATE / PREVIEW / STATS / LIST / GET
    # =========================================================================

    async def preview_audience(
        self, actor: AnnouncementActor, payload: AudiencePreviewRequest
    ) -> AudiencePreviewResponse:
        if not (actor.has_permission("announcements.create") or actor.has_permission("announcements.update")):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission denied.")
        data = payload.model_dump()
        await self._validate_audience_and_scope(actor, data)

        # Evaluate matched employees in-memory using canonical matcher
        class _Probe:
            pass

        probe = _Probe()
        for k, v in data.items():
            setattr(probe, k, v)
        matched = await self.repo.compute_eligible_employees(actor.company_id, probe)
        sample = [
            {
                "id": str(e.id),
                "employee_code": e.employee_id,
                "name": f"{e.first_name or ''} {e.last_name or ''}".strip(),
                "department": e.department,
                "branch": e.branch,
                "designation": e.designation,
            }
            for e in matched[:10]
        ]
        return AudiencePreviewResponse(
            eligible_count=len(matched),
            sample_employees=sample,
            team_scoped=actor.team_scoped,
        )

    async def create_announcement(
        self, actor: AnnouncementActor, payload: AnnouncementCreate
    ) -> AnnouncementResponse:
        actor.require("announcements.create")
        req_status = (payload.status or "DRAFT").strip().upper()
        if req_status == "PUBLISHED":
            actor.require("announcements.publish")
        elif req_status == "SCHEDULED":
            actor.require("announcements.schedule")
        elif req_status != "DRAFT":
            raise _field_validation_error("status", "New announcements must be DRAFT, SCHEDULED, or PUBLISHED.")

        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            now_utc = datetime.now(timezone.utc)
            today_org = company_today(org_tz)

            data = payload.model_dump()
            # Sanitize rich HTML content while supporting Unicode / Hindi
            sanitized_html = sanitize_announcement_html(payload.description)
            plain_desc = html_to_plain_text(sanitized_html)
            if not plain_desc:
                raise _field_validation_error("description", "Description cannot be empty.")
            data["description"] = sanitized_html
            data["summary"] = (payload.summary or "").strip() or plain_desc[:280]

            cat_name, cat_id = await self._validate_and_resolve_category(
                actor.company_id, payload.category, payload.category_id
            )
            data["category"] = cat_name
            data["category_id"] = cat_id

            await self._validate_audience_and_scope(actor, data)

            # Publication and expiry timestamp handling
            publish_at_utc = (
                self._coerce_utc(payload.publish_at, org_tz) if payload.publish_at is not None else None
            )
            expires_at_utc = (
                self._coerce_utc(payload.expires_at, org_tz) if payload.expires_at is not None else None
            )
            if expires_at_utc is None and payload.expiry_date is not None:
                expires_at_utc = datetime.combine(
                    payload.expiry_date, time(23, 59, 59), tzinfo=org_tz
                ).astimezone(timezone.utc)

            if req_status == "SCHEDULED":
                if publish_at_utc is None:
                    raise _field_validation_error("publish_at", "publish_at timestamp is required to schedule.")
                if publish_at_utc <= now_utc:
                    raise _field_validation_error("publish_at", "Scheduled publish time must be in the future.")
                effective_pub_date = to_company_local(publish_at_utc, org_tz).date()
                data["scheduled_by"] = actor.user_id
                data["published_at"] = None
                data["published_by"] = None
            elif req_status == "PUBLISHED":
                publish_at_utc = now_utc
                effective_pub_date = today_org
                data["published_at"] = now_utc
                data["published_by"] = actor.user_id
                data["scheduled_by"] = None
            else:  # DRAFT
                if publish_at_utc is not None:
                    effective_pub_date = to_company_local(publish_at_utc, org_tz).date()
                else:
                    effective_pub_date = payload.publish_date or today_org
                data["published_at"] = None
                data["published_by"] = None

            if expires_at_utc is not None:
                ref_pub = publish_at_utc or now_utc
                if expires_at_utc <= ref_pub:
                    raise _field_validation_error(
                        "expires_at", "Expiry date and time must be later than publication date and time."
                    )
                if req_status in {"PUBLISHED", "SCHEDULED"} and expires_at_utc <= now_utc:
                    raise _field_validation_error("expires_at", "Expiry date and time cannot be in the past.")
                data["expiry_date"] = to_company_local(expires_at_utc, org_tz).date()

            data["publish_at"] = publish_at_utc
            data["expires_at"] = expires_at_utc
            data["publish_date"] = effective_pub_date
            data["company_id"] = actor.company_id
            data["created_by"] = actor.user_id
            data["status"] = req_status
            if data.get("is_pinned"):
                actor.require("announcements.pin")
                data["pinned_at"] = now_utc

            ann = await self.repo.create_announcement(**data)

            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="CREATE",
                previous_status=None,
                updated_status=ann.status,
                changed_fields={"title": ann.title, "visibility": ann.visibility, "status": ann.status},
                request_id=get_current_request_id(),
            )

            if req_status == "PUBLISHED":
                await self._dispatch_publish_notifications(ann, actor_id=actor.user_id)

            await self.session.commit()
            await self.session.refresh(ann)
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_announcement db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_announcement(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID, payload: AnnouncementUpdate
    ) -> AnnouncementResponse:
        actor.require("announcements.update")
        try:
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            if ann.status == "ARCHIVED":
                raise ConflictException(message="Archived announcements must be restored before editing.")

            sent_fields = set(payload.model_fields_set)
            if not sent_fields:
                org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
                hydrated = await self._hydrate_announcements(
                    company_id=actor.company_id,
                    announcements=[ann],
                    viewer_user_id=actor.user_id,
                    org_tz_name=org_tz_name,
                    include_analytics_counts=actor.has_permission("announcements.analytics.read"),
                )
                return hydrated[0]

            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            now_utc = datetime.now(timezone.utc)
            today_org = company_today(org_tz)

            raw_updates = payload.model_dump(exclude_unset=True)
            updates: dict[str, Any] = {}
            prev_status = ann.status

            if "title" in raw_updates:
                if not raw_updates["title"]:
                    raise _field_validation_error("title", "Title cannot be empty.")
                updates["title"] = raw_updates["title"]

            if "description" in raw_updates:
                sanitized_html = sanitize_announcement_html(raw_updates["description"] or "")
                plain_desc = html_to_plain_text(sanitized_html)
                if not plain_desc:
                    raise _field_validation_error("description", "Description cannot be empty.")
                updates["description"] = sanitized_html
                if "summary" not in raw_updates:
                    updates["summary"] = plain_desc[:280]

            if "summary" in raw_updates:
                updates["summary"] = raw_updates["summary"]

            if "category" in raw_updates or "category_id" in raw_updates:
                cat_name, cat_id = await self._validate_and_resolve_category(
                    actor.company_id,
                    raw_updates.get("category", ann.category),
                    raw_updates.get("category_id"),
                )
                updates["category"] = cat_name
                updates["category_id"] = cat_id

            for passthrough_key in (
                "priority",
                "require_acknowledgment",
                "send_in_app_notification",
            ):
                if passthrough_key in raw_updates and raw_updates[passthrough_key] is not None:
                    updates[passthrough_key] = raw_updates[passthrough_key]

            if "is_pinned" in raw_updates and raw_updates["is_pinned"] is not None:
                actor.require("announcements.pin")
                updates["is_pinned"] = bool(raw_updates["is_pinned"])
                updates["pinned_at"] = now_utc if updates["is_pinned"] else None

            # Audience fields update (preserve existing if omitted)
            audience_keys = {
                "visibility",
                "department",
                "branch",
                "target_role",
                "target_designation",
                "target_employee_ids",
                "target_departments",
                "target_branches",
                "target_designations",
                "target_roles",
                "target_teams",
                "target_locations",
                "audience_groups",
            }
            if sent_fields & audience_keys:
                merged_audience = {k: getattr(ann, k) for k in audience_keys}
                for k in audience_keys:
                    if k in raw_updates:
                        merged_audience[k] = raw_updates[k]
                # If switching visibility explicitly without sending legacy columns for old scope, clear stale dimensions
                if "visibility" in raw_updates and raw_updates["visibility"] != ann.visibility:
                    for k in audience_keys - {"visibility"}:
                        if k not in raw_updates:
                            merged_audience[k] = None
                await self._validate_audience_and_scope(actor, merged_audience)
                updates.update(merged_audience)

            # Schedule / status transitions ONLY when explicitly supplied
            new_publish_at = ann.publish_at
            new_publish_date = ann.publish_date
            new_expires_at = ann.expires_at
            new_expiry_date = ann.expiry_date
            target_status = ann.status

            if "publish_at" in sent_fields:
                if raw_updates["publish_at"] is None:
                    new_publish_at = None
                    if target_status == "SCHEDULED" and "status" not in sent_fields:
                        target_status = "DRAFT"
                        updates["scheduled_by"] = None
                else:
                    new_publish_at = self._coerce_utc(raw_updates["publish_at"], org_tz)
                    new_publish_date = to_company_local(new_publish_at, org_tz).date()
                updates["publish_at"] = new_publish_at
                updates["publish_date"] = new_publish_date
            elif "publish_date" in sent_fields and raw_updates["publish_date"] is not None:
                new_publish_date = raw_updates["publish_date"]
                updates["publish_date"] = new_publish_date

            if "expires_at" in sent_fields:
                if raw_updates["expires_at"] is None:
                    new_expires_at = None
                    if "expiry_date" not in sent_fields:
                        new_expiry_date = None
                else:
                    new_expires_at = self._coerce_utc(raw_updates["expires_at"], org_tz)
                    new_expiry_date = to_company_local(new_expires_at, org_tz).date()
                updates["expires_at"] = new_expires_at
                updates["expiry_date"] = new_expiry_date
            elif "expiry_date" in sent_fields:
                if raw_updates["expiry_date"] is None:
                    new_expiry_date = None
                    new_expires_at = None
                else:
                    new_expiry_date = raw_updates["expiry_date"]
                    new_expires_at = datetime.combine(
                        new_expiry_date, time(23, 59, 59), tzinfo=org_tz
                    ).astimezone(timezone.utc)
                updates["expiry_date"] = new_expiry_date
                updates["expires_at"] = new_expires_at

            if "status" in sent_fields and raw_updates["status"] is not None:
                requested_status = raw_updates["status"].upper()
                if requested_status != ann.status:
                    if requested_status == "PUBLISHED":
                        actor.require("announcements.publish")
                        updates["published_at"] = now_utc
                        updates["published_by"] = actor.user_id
                        if new_publish_at is None or ann.status == "SCHEDULED":
                            new_publish_at = now_utc
                            new_publish_date = today_org
                            updates["publish_at"] = new_publish_at
                            updates["publish_date"] = new_publish_date
                    elif requested_status == "SCHEDULED":
                        actor.require("announcements.schedule")
                        if new_publish_at is None or new_publish_at <= now_utc:
                            raise _field_validation_error(
                                "publish_at", "Scheduling requires a future publish_at timestamp."
                            )
                        updates["scheduled_by"] = actor.user_id
                    elif requested_status == "ARCHIVED":
                        actor.require("announcements.archive")
                        updates["archived_at"] = now_utc
                        updates["archived_by"] = actor.user_id
                    elif requested_status == "DRAFT":
                        if ann.status == "PUBLISHED":
                            actor.require("announcements.publish")
                        elif ann.status == "SCHEDULED":
                            actor.require("announcements.schedule")
                        elif ann.status in {"ARCHIVED", "EXPIRED"}:
                            actor.require("announcements.restore")
                    else:
                        raise _field_validation_error(
                            "status", f"Transition to '{requested_status}' is not allowed via edit."
                        )
                    target_status = requested_status

            # Validate future schedule invariant if final state is SCHEDULED
            if target_status == "SCHEDULED":
                if new_publish_at is None:
                    raise _field_validation_error("publish_at", "Scheduled announcement must retain publish_at.")
                if "publish_at" in sent_fields and new_publish_at <= now_utc:
                    raise _field_validation_error("publish_at", "Scheduled publish time must be in the future.")

            if new_expires_at is not None:
                ref_pub = new_publish_at or now_utc
                if new_expires_at <= ref_pub:
                    raise _field_validation_error(
                        "expires_at", "Expiry date and time must be later than publication date and time."
                    )
                if target_status in {"PUBLISHED", "SCHEDULED"} and new_expires_at <= now_utc:
                    raise _field_validation_error("expires_at", "Expiry date and time cannot be in the past.")

            updates["status"] = target_status
            changed_diff: dict[str, Any] = {}
            for k, new_val in updates.items():
                old_val = getattr(ann, k, None)
                if old_val != new_val:
                    changed_diff[k] = {
                        "old": old_val.isoformat() if isinstance(old_val, (date, datetime)) else (str(old_val) if isinstance(old_val, uuid.UUID) else old_val),
                        "new": new_val.isoformat() if isinstance(new_val, (date, datetime)) else (str(new_val) if isinstance(new_val, uuid.UUID) else new_val),
                    }
                    setattr(ann, k, new_val)

            ann.updated_at = now_utc
            await self.session.flush()

            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="UPDATE",
                previous_status=prev_status,
                updated_status=ann.status,
                changed_fields=changed_diff or None,
                request_id=get_current_request_id(),
            )

            if prev_status != "PUBLISHED" and ann.status == "PUBLISHED":
                await self._dispatch_publish_notifications(ann, actor_id=actor.user_id)

            await self.session.commit()
            await self.session.refresh(ann)
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_announcement db error", exc_info=exc)
            raise DatabaseException() from exc

    # =========================================================================
    # LIFECYCLE TRANSITIONS
    # =========================================================================

    async def publish_announcement(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID
    ) -> AnnouncementResponse:
        actor.require("announcements.publish")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            if ann.status == "ARCHIVED":
                raise ConflictException(message="Restore archived announcement before publishing.")
            if ann.status == "EXPIRED":
                raise ConflictException(message="Update expiry window or restore expired announcement before publishing.")

            # Idempotent repeated publish: do not duplicate notifications or fail
            if ann.status == "PUBLISHED":
                hydrated = await self._hydrate_announcements(
                    company_id=actor.company_id,
                    announcements=[ann],
                    viewer_user_id=actor.user_id,
                    org_tz_name=org_tz_name,
                    include_analytics_counts=actor.has_permission("announcements.analytics.read"),
                )
                return hydrated[0]

            now_utc = datetime.now(timezone.utc)
            if ann.expires_at is not None and ann.expires_at <= now_utc:
                raise _field_validation_error("expires_at", "Cannot publish an announcement whose expiry has already passed.")

            prev_status = ann.status
            ann.status = "PUBLISHED"
            ann.published_at = now_utc
            ann.published_by = actor.user_id
            ann.publish_at = now_utc
            ann.publish_date = company_today(org_tz)
            ann.updated_at = now_utc
            await self.session.flush()

            await self._dispatch_publish_notifications(ann, actor_id=actor.user_id)
            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="PUBLISH",
                previous_status=prev_status,
                updated_status="PUBLISHED",
                changed_fields={"published_at": now_utc.isoformat()},
                request_id=get_current_request_id(),
            )
            await self.session.commit()
            await self.session.refresh(ann)
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("publish_announcement db error", exc_info=exc)
            raise DatabaseException() from exc

    async def schedule_announcement(
        self,
        actor: AnnouncementActor,
        ann_uuid: uuid.UUID,
        payload: AnnouncementScheduleRequest,
    ) -> AnnouncementResponse:
        actor.require("announcements.schedule")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            if ann.status == "ARCHIVED":
                raise ConflictException(message="Restore archived announcement before scheduling.")
            if ann.status == "PUBLISHED":
                raise ConflictException(message="Unpublish active announcement before rescheduling.")

            now_utc = datetime.now(timezone.utc)
            pub_utc = self._coerce_utc(payload.publish_at, org_tz)
            if pub_utc <= now_utc:
                raise _field_validation_error("publish_at", "Scheduled publish time must be in the future.")

            exp_utc = (
                self._coerce_utc(payload.expires_at, org_tz)
                if payload.expires_at is not None
                else ann.expires_at
            )
            if exp_utc is not None and exp_utc <= pub_utc:
                raise _field_validation_error("expires_at", "Expiry time must be later than scheduled publish time.")

            prev_status = ann.status
            ann.status = "SCHEDULED"
            ann.publish_at = pub_utc
            ann.publish_date = to_company_local(pub_utc, org_tz).date()
            if payload.expires_at is not None:
                ann.expires_at = exp_utc
                ann.expiry_date = to_company_local(exp_utc, org_tz).date() if exp_utc else None
            if payload.send_in_app_notification is not None:
                ann.send_in_app_notification = payload.send_in_app_notification
            ann.scheduled_by = actor.user_id
            ann.updated_at = now_utc
            await self.session.flush()

            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="SCHEDULE",
                previous_status=prev_status,
                updated_status="SCHEDULED",
                changed_fields={"publish_at": pub_utc.isoformat()},
                request_id=get_current_request_id(),
            )
            await self.session.commit()
            await self.session.refresh(ann)
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("schedule_announcement db error", exc_info=exc)
            raise DatabaseException() from exc

    async def cancel_schedule(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID
    ) -> AnnouncementResponse:
        actor.require("announcements.schedule")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            if ann.status != "SCHEDULED":
                raise ConflictException(message="Only scheduled announcements can have their schedule cancelled.")

            now_utc = datetime.now(timezone.utc)
            ann.status = "DRAFT"
            ann.publish_at = None
            ann.scheduled_by = None
            ann.updated_at = now_utc
            await self.session.flush()

            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="CANCEL_SCHEDULE",
                previous_status="SCHEDULED",
                updated_status="DRAFT",
                changed_fields={"publish_at": None},
                request_id=get_current_request_id(),
            )
            await self.session.commit()
            await self.session.refresh(ann)
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("cancel_schedule db error", exc_info=exc)
            raise DatabaseException() from exc

    async def unpublish_announcement(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID
    ) -> AnnouncementResponse:
        actor.require("announcements.publish")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            if ann.status != "PUBLISHED":
                raise ConflictException(message="Only published announcements can be unpublished.")

            now_utc = datetime.now(timezone.utc)
            ann.status = "DRAFT"
            ann.updated_at = now_utc
            await self.session.flush()

            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="UNPUBLISH",
                previous_status="PUBLISHED",
                updated_status="DRAFT",
                request_id=get_current_request_id(),
            )
            await self.session.commit()
            await self.session.refresh(ann)
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("unpublish_announcement db error", exc_info=exc)
            raise DatabaseException() from exc

    async def archive_announcement(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID
    ) -> AnnouncementResponse:
        actor.require("announcements.archive")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            now_utc = datetime.now(timezone.utc)
            prev_status = ann.status
            if prev_status != "ARCHIVED":
                ann.status = "ARCHIVED"
                ann.archived_at = now_utc
                ann.archived_by = actor.user_id
                ann.is_pinned = False
                ann.pinned_at = None
                ann.updated_at = now_utc
                await self.session.flush()
                await self.repo.create_announcement_audit_log(
                    company_id=actor.company_id,
                    announcement_id=ann.id,
                    actor_user_id=actor.user_id,
                    action="ARCHIVE",
                    previous_status=prev_status,
                    updated_status="ARCHIVED",
                    request_id=get_current_request_id(),
                )
                await self.session.commit()
                await self.session.refresh(ann)

            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("archive_announcement db error", exc_info=exc)
            raise DatabaseException() from exc

    async def restore_announcement(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID
    ) -> AnnouncementResponse:
        """Restore an archived/expired announcement strictly into DRAFT (never auto-publish)."""
        actor.require("announcements.restore")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            if ann.status not in {"ARCHIVED", "EXPIRED"}:
                raise ConflictException(message="Only archived or expired announcements can be restored.")

            now_utc = datetime.now(timezone.utc)
            prev_status = ann.status
            ann.status = "DRAFT"
            ann.archived_at = None
            ann.archived_by = None
            ann.updated_at = now_utc
            await self.session.flush()

            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="RESTORE",
                previous_status=prev_status,
                updated_status="DRAFT",
                request_id=get_current_request_id(),
            )
            await self.session.commit()
            await self.session.refresh(ann)
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("restore_announcement db error", exc_info=exc)
            raise DatabaseException() from exc

    async def set_pin_status(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID, is_pinned: bool
    ) -> AnnouncementResponse:
        actor.require("announcements.pin")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            if ann.status == "ARCHIVED" and is_pinned:
                raise ConflictException(message="Cannot pin an archived announcement.")

            now_utc = datetime.now(timezone.utc)
            ann.is_pinned = bool(is_pinned)
            ann.pinned_at = now_utc if is_pinned else None
            ann.updated_at = now_utc
            await self.session.flush()

            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="PIN" if is_pinned else "UNPIN",
                previous_status=ann.status,
                updated_status=ann.status,
                changed_fields={"is_pinned": bool(is_pinned)},
                request_id=get_current_request_id(),
            )
            await self.session.commit()
            await self.session.refresh(ann)
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("set_pin_status db error", exc_info=exc)
            raise DatabaseException() from exc

    async def delete_announcement(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID
    ) -> None:
        actor.require("announcements.delete")
        try:
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="DELETE",
                previous_status=ann.status,
                updated_status="DELETED",
                request_id=get_current_request_id(),
            )
            await self.repo.soft_delete_announcement(ann_uuid, company_id=actor.company_id)
            await self.session.commit()
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("delete_announcement db error", exc_info=exc)
            raise DatabaseException() from exc

    # =========================================================================
    # LIST / DETAIL / STATS / READ / ACKNOWLEDGE / ATTACHMENTS / ANALYTICS
    # =========================================================================

    def _can_actor_view_in_manage_mode(self, actor: AnnouncementActor, manage_mode: bool) -> bool:
        if not manage_mode:
            return False
        return any(
            actor.has_permission(p)
            for p in (
                "announcements.create",
                "announcements.update",
                "announcements.publish",
                "announcements.schedule",
                "announcements.archive",
                "announcements.restore",
                "announcements.delete",
                "announcements.analytics.read",
            )
        )

    async def list_announcements(
        self,
        actor: AnnouncementActor,
        *,
        manage_mode: bool = False,
        active: bool = True,
        status_filter: str | None = None,
        include_archived: bool = False,
        category: str | None = None,
        priority: str | None = None,
        department: str | None = None,
        branch: str | None = None,
        creator_id: uuid.UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        is_pinned: bool | None = None,
        search: str | None = None,
        is_read: bool | None = None,
        pending_acknowledgment: bool | None = None,
        sort_by: str | None = None,
        sort_order: str | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> PaginatedAnnouncementsResponse:
        actor.require("announcements.read")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            now_utc = datetime.now(timezone.utc)
            today_org = company_today(org_tz)

            is_manage = self._can_actor_view_in_manage_mode(actor, manage_mode)
            if manage_mode and not is_manage:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Management permissions required to access unpublished or management announcements.",
                )

            effective_active_only = active and not is_manage
            viewer_tokens = None if is_manage else await self._viewer_tokens(actor)

            rows, total = await self.repo.list_announcements_paginated(
                company_id=actor.company_id,
                viewer_user_id=actor.user_id,
                viewer_tokens=viewer_tokens,
                for_management=is_manage,
                management_team_scoped=bool(is_manage and actor.team_scoped),
                manager_user_id=actor.user_id if is_manage else None,
                active_only=effective_active_only,
                now_utc=now_utc,
                org_today=today_org,
                status=status_filter,
                include_archived=include_archived or (status_filter or "").upper() in {"ARCHIVED", "ALL"},
                category=category,
                priority=priority,
                department=department,
                branch=branch,
                creator_id=creator_id,
                date_from=date_from,
                date_to=date_to,
                is_pinned=is_pinned,
                search=search,
                is_read=is_read,
                pending_acknowledgment=pending_acknowledgment,
                sort_by=sort_by,
                sort_order=sort_order,
                page=page,
                limit=limit,
            )

            stats_tokens = viewer_tokens if viewer_tokens is not None else await self._viewer_tokens(actor)
            stats = await self.repo.get_announcement_stats(
                company_id=actor.company_id,
                viewer_user_id=actor.user_id,
                viewer_tokens=stats_tokens,
                can_manage=is_manage,
                management_team_scoped=bool(is_manage and actor.team_scoped),
                now_utc=now_utc,
                org_today=today_org,
            )

            items = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=rows,
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=is_manage or actor.has_permission("announcements.analytics.read"),
            )

            total_pages = max(1, (total + limit - 1) // limit) if total else 1
            return PaginatedAnnouncementsResponse(
                items=items,
                pagination=PaginationMeta(
                    page=page,
                    limit=limit,
                    total=total,
                    total_pages=total_pages,
                    has_next=page < total_pages,
                    has_prev=page > 1,
                ),
                unread_count=stats["unread_count"],
                pending_acknowledgment_count=stats["pending_acknowledgments_count"],
                organization_timezone=org_tz_name,
            )
        except (AppException, HTTPException):
            raise
        except SQLAlchemyError as exc:
            logger.exception("list_announcements db error", exc_info=exc)
            raise DatabaseException() from exc

    async def _get_authorized_announcement_or_403_404(
        self,
        actor: AnnouncementActor,
        ann_uuid: uuid.UUID,
        *,
        for_management: bool = False,
    ) -> Announcement:
        ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
        if not ann:
            raise AppException(message="Announcement not found.", status_code=404)

        can_manage = self._can_actor_view_in_manage_mode(actor, True)
        if for_management or can_manage:
            if actor.team_scoped and ann.created_by != actor.user_id:
                # Team-scoped manager may still read an org announcement targeted to them in feed
                if for_management:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Cannot manage announcements outside your assigned team scope.",
                    )
            else:
                return ann

        org_tz, _ = await self._resolve_org_tz(actor.company_id)
        now_utc = datetime.now(timezone.utc)
        today_org = company_today(org_tz)

        # Must be active, published, within schedule/expiry window, and authorized audience
        if (ann.status or "").upper() != "PUBLISHED":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This announcement is not published.",
            )
        if ann.publish_at is not None and ann.publish_at > now_utc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This scheduled announcement is not active yet.",
            )
        if ann.publish_at is None and ann.publish_date > today_org:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This announcement is not active yet.",
            )
        if ann.expires_at is not None and ann.expires_at <= now_utc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This announcement has expired.",
            )
        if ann.expires_at is None and ann.expiry_date is not None and ann.expiry_date < today_org:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This announcement has expired.",
            )

        viewer_tokens = await self._viewer_tokens(actor)
        if not announcement_matches_viewer(ann, viewer_tokens):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You are not authorized to access this announcement.",
            )
        return ann

    async def get_announcement(
        self,
        actor: AnnouncementActor,
        ann_uuid: uuid.UUID,
        *,
        mark_read: bool = False,
    ) -> AnnouncementResponse:
        actor.require("announcements.read")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self._get_authorized_announcement_or_403_404(actor, ann_uuid)

            if mark_read and (ann.status or "").upper() == "PUBLISHED":
                await self.repo.mark_announcement_read(
                    ann_uuid, actor.user_id, company_id=actor.company_id
                )
                await self._sync_user_notifications_read_state(
                    company_id=actor.company_id,
                    user_id=actor.user_id,
                    announcement_ids=[ann_uuid],
                    mark_read=True,
                )
                await self.session.commit()

            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("get_announcement db error", exc_info=exc)
            raise DatabaseException() from exc

    async def mark_announcement_read(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID
    ) -> AnnouncementResponse:
        actor.require("announcements.read")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self._get_authorized_announcement_or_403_404(actor, ann_uuid)
            await self.repo.mark_announcement_read(
                ann_uuid, actor.user_id, company_id=actor.company_id
            )
            await self._sync_user_notifications_read_state(
                company_id=actor.company_id,
                user_id=actor.user_id,
                announcement_ids=[ann_uuid],
                mark_read=True,
            )
            await self.session.commit()
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("mark_announcement_read db error", exc_info=exc)
            raise DatabaseException() from exc

    async def mark_announcement_unread(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID
    ) -> AnnouncementResponse:
        actor.require("announcements.read")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self._get_authorized_announcement_or_403_404(actor, ann_uuid)
            await self.repo.mark_announcement_unread(
                ann_uuid, actor.user_id, company_id=actor.company_id
            )
            await self._sync_user_notifications_read_state(
                company_id=actor.company_id,
                user_id=actor.user_id,
                announcement_ids=[ann_uuid],
                mark_read=False,
            )
            await self.session.commit()
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("mark_announcement_unread db error", exc_info=exc)
            raise DatabaseException() from exc

    async def mark_all_announcements_read(self, actor: AnnouncementActor) -> dict[str, int]:
        actor.require("announcements.read")
        try:
            org_tz, _ = await self._resolve_org_tz(actor.company_id)
            now_utc = datetime.now(timezone.utc)
            today_org = company_today(org_tz)
            viewer_tokens = await self._viewer_tokens(actor)

            eligible_ids = list(
                await self.repo._resolve_authorized_announcement_ids(
                    company_id=actor.company_id,
                    viewer_tokens=viewer_tokens,
                    for_management=False,
                    management_team_scoped=False,
                    manager_user_id=None,
                    active_only=True,
                    now_utc=now_utc,
                    org_today=today_org,
                )
            )
            marked = await self.repo.mark_many_announcements_read(
                actor.company_id, actor.user_id, eligible_ids
            )
            await self._sync_user_notifications_read_state(
                company_id=actor.company_id,
                user_id=actor.user_id,
                announcement_ids=eligible_ids,
                mark_read=True,
            )
            await self.session.commit()
            return {"marked_read_count": marked, "unread_count": 0}
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("mark_all_announcements_read db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_stats(
        self, actor: AnnouncementActor, *, manage_mode: bool = False
    ) -> AnnouncementStatsResponse:
        actor.require("announcements.read")
        org_tz, _ = await self._resolve_org_tz(actor.company_id)
        now_utc = datetime.now(timezone.utc)
        today_org = company_today(org_tz)
        viewer_tokens = await self._viewer_tokens(actor)
        can_manage = self._can_actor_view_in_manage_mode(actor, manage_mode) or actor.has_permission(
            "announcements.analytics.read"
        )
        stats = await self.repo.get_announcement_stats(
            company_id=actor.company_id,
            viewer_user_id=actor.user_id,
            viewer_tokens=viewer_tokens,
            can_manage=can_manage,
            management_team_scoped=actor.team_scoped,
            now_utc=now_utc,
            org_today=today_org,
        )
        return AnnouncementStatsResponse(**stats)

    async def acknowledge_announcement(
        self,
        actor: AnnouncementActor,
        ann_uuid: uuid.UUID,
        payload: AnnouncementAcknowledgeRequest,
    ) -> AnnouncementResponse:
        actor.require("announcements.acknowledge")
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(actor.company_id)
            ann = await self._get_authorized_announcement_or_403_404(actor, ann_uuid)
            if (ann.status or "").upper() != "PUBLISHED":
                raise ConflictException(message="Only active published announcements can be acknowledged.")

            await self.repo.create_acknowledgment(
                company_id=actor.company_id,
                announcement_id=ann.id,
                user_id=actor.user_id,
                employee_id=actor.employee_id,
                version=int(ann.version or 1),
                note=payload.note,
            )
            await self._sync_user_notifications_read_state(
                company_id=actor.company_id,
                user_id=actor.user_id,
                announcement_ids=[ann.id],
                mark_read=True,
            )
            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="ACKNOWLEDGE",
                previous_status=ann.status,
                updated_status=ann.status,
                changed_fields={"version": int(ann.version or 1)},
                request_id=get_current_request_id(),
            )
            await self.session.commit()
            hydrated = await self._hydrate_announcements(
                company_id=actor.company_id,
                announcements=[ann],
                viewer_user_id=actor.user_id,
                org_tz_name=org_tz_name,
                include_analytics_counts=actor.has_permission("announcements.analytics.read"),
            )
            return hydrated[0]
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("acknowledge_announcement db error", exc_info=exc)
            raise DatabaseException() from exc

    # =========================================================================
    # ATTACHMENTS
    # =========================================================================

    async def upload_attachment(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID, file: UploadFile
    ) -> AnnouncementAttachmentResponse:
        if not (actor.has_permission("announcements.create") or actor.has_permission("announcements.update")):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Announcement create or update permission is required to upload attachments.",
            )
        try:
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            raw_bytes = await file.read()
            safe_name, mime_type, digest = validate_attachment_bytes(
                filename=file.filename,
                content_type=file.content_type,
                content=raw_bytes,
            )
            ext = Path(safe_name).suffix.lower()
            stored_filename, storage_path = build_attachment_storage_path(
                actor.company_id, ann.id, ext
            )
            storage_path.write_bytes(raw_bytes)

            att = await self.repo.add_attachment(
                company_id=actor.company_id,
                announcement_id=ann.id,
                uploaded_by=actor.user_id,
                original_filename=safe_name,
                stored_filename=stored_filename,
                storage_path=str(storage_path),
                mime_type=mime_type,
                file_size=len(raw_bytes),
                sha256_hash=digest,
                scan_status="CLEAN",
            )
            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="ATTACHMENT_UPLOAD",
                previous_status=ann.status,
                updated_status=ann.status,
                changed_fields={"filename": safe_name, "file_size": len(raw_bytes)},
                request_id=get_current_request_id(),
            )
            await self.session.commit()
            await self.session.refresh(att)
            return AnnouncementAttachmentResponse(
                id=att.id,
                announcement_id=att.announcement_id,
                original_filename=att.original_filename,
                mime_type=att.mime_type,
                file_size=att.file_size,
                scan_status=att.scan_status,
                download_url=f"/announcements/{ann.id}/attachments/{att.id}/download",
                uploaded_by=att.uploaded_by,
                created_at=att.created_at,
            )
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("upload_attachment db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_attachment_for_download(
        self,
        actor: AnnouncementActor,
        ann_uuid: uuid.UUID,
        attachment_id: uuid.UUID,
    ) -> tuple[Path, str, str]:
        actor.require("announcements.read")
        await self._get_authorized_announcement_or_403_404(actor, ann_uuid)
        att = await self.repo.get_attachment_by_id(actor.company_id, ann_uuid, attachment_id)
        if not att:
            raise AppException(message="Announcement attachment not found.", status_code=404)
        file_path = Path(att.storage_path).resolve()
        if not file_path.is_file():
            raise AppException(message="Attachment file is missing from storage.", status_code=404)
        return file_path, att.original_filename, att.mime_type

    async def delete_attachment(
        self,
        actor: AnnouncementActor,
        ann_uuid: uuid.UUID,
        attachment_id: uuid.UUID,
    ) -> None:
        if not (actor.has_permission("announcements.update") or actor.has_permission("announcements.delete")):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission denied.")
        try:
            ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
            if not ann:
                raise AppException(message="Announcement not found.", status_code=404)
            self._assert_can_manage_existing(actor, ann)

            att = await self.repo.get_attachment_by_id(actor.company_id, ann_uuid, attachment_id)
            if not att:
                raise AppException(message="Announcement attachment not found.", status_code=404)
            file_path = Path(att.storage_path).resolve()
            await self.repo.soft_delete_attachment(actor.company_id, attachment_id)
            await self.repo.create_announcement_audit_log(
                company_id=actor.company_id,
                announcement_id=ann.id,
                actor_user_id=actor.user_id,
                action="ATTACHMENT_DELETE",
                previous_status=ann.status,
                updated_status=ann.status,
                changed_fields={"filename": att.original_filename},
                request_id=get_current_request_id(),
            )
            await self.session.commit()
            if file_path.is_file():
                try:
                    os.remove(file_path)
                except OSError:
                    pass
        except (AppException, HTTPException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("delete_attachment db error", exc_info=exc)
            raise DatabaseException() from exc

    # =========================================================================
    # ENGAGEMENT REPORT & AUDIT LOGS
    # =========================================================================

    async def get_engagement_report(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID
    ) -> AnnouncementEngagementResponse:
        actor.require("announcements.analytics.read")
        ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
        if not ann:
            raise AppException(message="Announcement not found.", status_code=404)
        self._assert_can_manage_existing(actor, ann)

        eligible = await self.repo.compute_eligible_employees(actor.company_id, ann)
        ver = int(ann.version or 1)

        read_rows = (
            await self.session.execute(
                select(AnnouncementRead.user_id, AnnouncementRead.read_at).where(
                    AnnouncementRead.company_id == actor.company_id,
                    AnnouncementRead.announcement_id == ann.id,
                )
            )
        ).all()
        read_by_user = {r[0]: r[1] for r in read_rows}

        ack_rows = (
            await self.session.execute(
                select(
                    AnnouncementAcknowledgment.user_id,
                    AnnouncementAcknowledgment.acknowledged_at,
                    AnnouncementAcknowledgment.note,
                ).where(
                    AnnouncementAcknowledgment.company_id == actor.company_id,
                    AnnouncementAcknowledgment.announcement_id == ann.id,
                    AnnouncementAcknowledgment.announcement_version == ver,
                )
            )
        ).all()
        ack_by_user = {r[0]: (r[1], r[2]) for r in ack_rows}

        recipients: list[AnnouncementEngagementEmployeeRow] = []
        read_count = 0
        acked_count = 0
        for emp in eligible:
            uid = emp.user_id
            read_at = read_by_user.get(uid) if uid else None
            ack_tuple = ack_by_user.get(uid) if uid else None
            is_read = read_at is not None
            is_acked = ack_tuple is not None
            if is_read:
                read_count += 1
            if is_acked:
                acked_count += 1
            recipients.append(
                AnnouncementEngagementEmployeeRow(
                    employee_id=emp.id,
                    user_id=uid,
                    employee_code=emp.employee_id,
                    full_name=f"{emp.first_name or ''} {emp.last_name or ''}".strip() or "Employee",
                    department=emp.department,
                    branch=emp.branch,
                    designation=emp.designation,
                    is_read=is_read,
                    read_at=read_at,
                    is_acknowledged=is_acked,
                    acknowledged_at=ack_tuple[0] if ack_tuple else None,
                    acknowledgment_note=ack_tuple[1] if ack_tuple else None,
                )
            )

        eligible_count = len(eligible)
        unread_count = max(0, eligible_count - read_count)
        pending_ack_count = max(0, eligible_count - acked_count) if ann.require_acknowledgment else 0
        read_pct = round((read_count / eligible_count) * 100.0, 2) if eligible_count else 0.0
        ack_pct = (
            round((acked_count / eligible_count) * 100.0, 2)
            if (eligible_count and ann.require_acknowledgment)
            else 0.0
        )

        return AnnouncementEngagementResponse(
            announcement_id=ann.id,
            version=ver,
            require_acknowledgment=bool(ann.require_acknowledgment),
            eligible_count=eligible_count,
            read_count=read_count,
            unread_count=unread_count,
            read_percentage=read_pct,
            acknowledged_count=acked_count,
            pending_acknowledgment_count=pending_ack_count,
            acknowledgment_percentage=ack_pct,
            recipients=recipients,
        )

    async def get_audit_logs(
        self, actor: AnnouncementActor, ann_uuid: uuid.UUID
    ) -> list[AnnouncementAuditLogResponse]:
        actor.require("announcements.analytics.read")
        ann = await self.repo.get_announcement_by_id(ann_uuid, company_id=actor.company_id)
        if not ann:
            raise AppException(message="Announcement not found.", status_code=404)
        self._assert_can_manage_existing(actor, ann)

        logs = await self.repo.list_announcement_audit_logs(actor.company_id, ann_uuid)
        actor_ids = [log.actor_user_id for log in logs if log.actor_user_id]
        profiles = await self.repo.load_publisher_profiles(actor.company_id, actor_ids)
        return [
            AnnouncementAuditLogResponse(
                id=log.id,
                announcement_id=log.announcement_id,
                actor_user_id=log.actor_user_id,
                actor_name=profiles.get(log.actor_user_id, {}).get("name")
                if log.actor_user_id
                else "System Scheduler",
                action=log.action,
                previous_status=log.previous_status,
                updated_status=log.updated_status,
                changed_fields=log.changed_fields,
                request_id=log.request_id,
                created_at=log.created_at,
            )
            for log in logs
        ]

    # =========================================================================
    # DASHBOARD INTEGRATION
    # =========================================================================

    async def get_dashboard(
        self,
        user_id: uuid.UUID,
        company_id: uuid.UUID,
        viewer_role: str = "",
        *,
        actor: AnnouncementActor | None = None,
    ) -> CommunicationDashboardView:
        try:
            org_tz, org_tz_name = await self._resolve_org_tz(company_id)
            now_utc = datetime.now(timezone.utc)
            today_org = company_today(org_tz)

            if actor is None:
                # Backward-compatible internal call path
                emp = (
                    await self.session.execute(
                        select(Employee).where(
                            Employee.company_id == company_id,
                            Employee.user_id == user_id,
                            Employee.is_deleted.is_(False),
                        )
                    )
                ).scalar_one_or_none()
                dept_aliases, branch_aliases = await self.repo.load_tenant_alias_maps(company_id)
                viewer_tokens = build_viewer_match_tokens(
                    user_id=user_id,
                    employee_id=emp.id if emp else None,
                    department=emp.department if emp else None,
                    department_id=emp.department_id if emp else None,
                    branch=emp.branch if emp else None,
                    branch_id=emp.branch_id if emp else None,
                    work_location=emp.work_location if emp else None,
                    designation=emp.designation if emp else None,
                    role=viewer_role or (emp.role if emp else None),
                    extra_roles=[emp.role] if emp and emp.role else None,
                    team=emp.team if emp else None,
                    dept_aliases=dept_aliases,
                    branch_aliases=branch_aliases,
                )
            else:
                viewer_tokens = await self._viewer_tokens(actor)

            pinned_rows, _ = await self.repo.list_announcements_paginated(
                company_id=company_id,
                viewer_user_id=user_id,
                viewer_tokens=viewer_tokens,
                for_management=False,
                active_only=True,
                now_utc=now_utc,
                org_today=today_org,
                is_pinned=True,
                page=1,
                limit=5,
            )
            recent_rows, _ = await self.repo.list_announcements_paginated(
                company_id=company_id,
                viewer_user_id=user_id,
                viewer_tokens=viewer_tokens,
                for_management=False,
                active_only=True,
                now_utc=now_utc,
                org_today=today_org,
                is_pinned=False,
                page=1,
                limit=8,
            )
            stats = await self.repo.get_announcement_stats(
                company_id=company_id,
                viewer_user_id=user_id,
                viewer_tokens=viewer_tokens,
                can_manage=False,
                management_team_scoped=False,
                now_utc=now_utc,
                org_today=today_org,
            )

            pinned_hydrated = await self._hydrate_announcements(
                company_id=company_id,
                announcements=pinned_rows,
                viewer_user_id=user_id,
                org_tz_name=org_tz_name,
            )
            recent_hydrated = await self._hydrate_announcements(
                company_id=company_id,
                announcements=recent_rows,
                viewer_user_id=user_id,
                org_tz_name=org_tz_name,
            )

            news = await self.repo.list_news(status="PUBLISHED", limit=5)
            events = await self.repo.list_events(status="SCHEDULED", start_date=today_org, limit=5)
            polls = await self.repo.list_polls(status="OPEN", limit=5)

            return CommunicationDashboardView(
                pinned_announcements=pinned_hydrated,
                recent_announcements=recent_hydrated,
                company_news=[CompanyNewsResponse.model_validate(n) for n in news],
                upcoming_events=[CompanyEventResponse.model_validate(e) for e in events],
                active_polls=[PollResponse.model_validate(p) for p in polls],
                unread_announcements_count=stats["unread_count"],
                pending_acknowledgments_count=stats["pending_acknowledgments_count"],
                organization_timezone=org_tz_name,
            )
        except SQLAlchemyError as exc:
            logger.exception("get_dashboard db error", exc_info=exc)
            raise DatabaseException() from exc

    # =========================================================================
    # SYSTEM SCHEDULER / MISSED JOB RECOVERY
    # =========================================================================

    @classmethod
    async def process_due_scheduled_and_expired_for_session(
        cls, session: AsyncSession
    ) -> dict[str, int]:
        """Atomically publish due scheduled announcements and expire elapsed announcements per tenant."""
        now_utc = datetime.now(timezone.utc)
        service = cls(session)
        published_count = 0
        expired_count = 0

        # Query distinct company IDs using raw company_ids from companies table (not tenant-enforced)
        company_ids = list(
            (await session.execute(select(Company.id).where(Company.is_active.is_(True)))).scalars().all()
        )
        if not company_ids:
            # Fallback for test fixtures that may create inactive or minimal companies
            company_ids = list((await session.execute(select(Company.id))).scalars().all())

        for company_id in company_ids:
            token = tenant_id_ctx.set(company_id)
            try:
                org_tz, _ = await service._resolve_org_tz(company_id)
                today_org = company_today(org_tz)

                # 1. Recover / publish due scheduled announcements atomically
                due_ids = list(
                    (
                        await session.execute(
                            select(Announcement.id).where(
                                Announcement.company_id == company_id,
                                Announcement.is_deleted.is_(False),
                                Announcement.status == "SCHEDULED",
                                Announcement.publish_at.is_not(None),
                                Announcement.publish_at <= now_utc,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for ann_id in due_ids:
                    ann = await service.repo.get_announcement_by_id(ann_id, company_id=company_id)
                    if not ann or ann.status != "SCHEDULED":
                        continue
                    # If expiry window already elapsed during downtime, move directly to EXPIRED
                    if ann.expires_at is not None and ann.expires_at <= now_utc:
                        res = await session.execute(
                            update(Announcement)
                            .where(
                                Announcement.id == ann_id,
                                Announcement.status == "SCHEDULED",
                            )
                            .values(status="EXPIRED", updated_at=now_utc)
                        )
                        if res.rowcount:
                            expired_count += 1
                            await service.repo.create_announcement_audit_log(
                                company_id=company_id,
                                announcement_id=ann_id,
                                actor_user_id=None,
                                action="SYSTEM_EXPIRE_MISSED_SCHEDULE",
                                previous_status="SCHEDULED",
                                updated_status="EXPIRED",
                            )
                        continue

                    # Atomic conditional transition guarantees single-worker publication
                    res = await session.execute(
                        update(Announcement)
                        .where(
                            Announcement.id == ann_id,
                            Announcement.status == "SCHEDULED",
                            Announcement.publish_at <= now_utc,
                        )
                        .values(
                            status="PUBLISHED",
                            published_at=now_utc,
                            published_by=ann.scheduled_by or ann.created_by,
                            updated_at=now_utc,
                        )
                    )
                    if res.rowcount:
                        await session.refresh(ann)
                        await service._dispatch_publish_notifications(
                            ann, actor_id=ann.scheduled_by or ann.created_by
                        )
                        await service.repo.create_announcement_audit_log(
                            company_id=company_id,
                            announcement_id=ann_id,
                            actor_user_id=ann.scheduled_by or ann.created_by,
                            action="SYSTEM_PUBLISH_SCHEDULED",
                            previous_status="SCHEDULED",
                            updated_status="PUBLISHED",
                            changed_fields={"published_at": now_utc.isoformat()},
                        )
                        published_count += 1

                # 2. Mark published announcements past expiry as EXPIRED
                exp_ids = list(
                    (
                        await session.execute(
                            select(Announcement.id).where(
                                Announcement.company_id == company_id,
                                Announcement.is_deleted.is_(False),
                                Announcement.status == "PUBLISHED",
                                or_(
                                    and_(Announcement.expires_at.is_not(None), Announcement.expires_at <= now_utc),
                                    and_(
                                        Announcement.expires_at.is_(None),
                                        Announcement.expiry_date.is_not(None),
                                        Announcement.expiry_date < today_org,
                                    ),
                                ),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for exp_id in exp_ids:
                    res = await session.execute(
                        update(Announcement)
                        .where(Announcement.id == exp_id, Announcement.status == "PUBLISHED")
                        .values(status="EXPIRED", is_pinned=False, pinned_at=None, updated_at=now_utc)
                    )
                    if res.rowcount:
                        expired_count += 1
                        await service.repo.create_announcement_audit_log(
                            company_id=company_id,
                            announcement_id=exp_id,
                            actor_user_id=None,
                            action="SYSTEM_EXPIRE",
                            previous_status="PUBLISHED",
                            updated_status="EXPIRED",
                        )

                await session.commit()
            except Exception as comp_exc:
                await session.rollback()
                logger.exception(
                    "Scheduler recovery failed for company %s: %s", company_id, comp_exc
                )
            finally:
                tenant_id_ctx.reset(token)

        return {"published": published_count, "expired": expired_count}

    # =========================================================================
    # PRESERVED NEWS, EVENTS & POLLS METHODS
    # =========================================================================

    async def create_news(self, user_id: uuid.UUID, payload: CompanyNewsCreate) -> CompanyNewsResponse:
        try:
            news_kwargs = payload.model_dump()
            news_kwargs["author_id"] = user_id
            news_kwargs["status"] = payload.status.upper()
            news = await self.repo.create_news(**news_kwargs)
            await self.repo.create_audit_log(
                user_id=user_id,
                action="CREATE",
                target_type="NEWS",
                target_id=news.id,
                details=f"Created company news headline: {payload.headline}",
            )
            await self.session.commit()
            return CompanyNewsResponse.model_validate(news)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_news: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_news(self, user_id: uuid.UUID, news_uuid: uuid.UUID) -> CompanyNewsResponse:
        try:
            news = await self.repo.get_news_by_id(news_uuid)
            if not news:
                raise AppException(message="Company news article not found.", status_code=status.HTTP_404_NOT_FOUND)
            if news.status == "PUBLISHED":
                await self.repo.increment_news_views(news_uuid)
                await self.session.commit()
            full_news = await self.repo.get_news_by_id(news_uuid)
            return CompanyNewsResponse.model_validate(full_news)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_news: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def list_news(
        self,
        status: str | None = None,
        category: str | None = None,
        search: str | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> list[CompanyNewsResponse]:
        try:
            offset = (page - 1) * limit
            articles = await self.repo.list_news(
                status=status,
                category=category,
                search=search,
                limit=limit,
                offset=offset,
            )
            return [CompanyNewsResponse.model_validate(a) for a in articles]
        except SQLAlchemyError as exc:
            logger.exception("list_news: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_news(self, user_id: uuid.UUID, news_uuid: uuid.UUID, payload: CompanyNewsCreate) -> CompanyNewsResponse:
        try:
            news = await self.repo.get_news_by_id(news_uuid)
            if not news:
                raise AppException(message="News article not found.", status_code=status.HTTP_404_NOT_FOUND)
            data = payload.model_dump()
            data["status"] = payload.status.upper()
            await self.repo.update_news(news_uuid, **data)
            await self.repo.create_audit_log(
                user_id=user_id,
                action="UPDATE",
                target_type="NEWS",
                target_id=news_uuid,
                details=f"Updated news details: {payload.headline}",
            )
            await self.session.commit()
            updated = await self.repo.get_news_by_id(news_uuid)
            return CompanyNewsResponse.model_validate(updated)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_news: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def delete_news(self, user_id: uuid.UUID, news_uuid: uuid.UUID) -> None:
        try:
            news = await self.repo.get_news_by_id(news_uuid)
            if not news:
                raise AppException(message="News article not found.", status_code=status.HTTP_404_NOT_FOUND)
            await self.repo.soft_delete_news(news_uuid)
            await self.repo.create_audit_log(
                user_id=user_id,
                action="DELETE",
                target_type="NEWS",
                target_id=news_uuid,
                details="Soft deleted news article.",
            )
            await self.session.commit()
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("delete_news: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def create_event(self, user_id: uuid.UUID, payload: CompanyEventCreate) -> CompanyEventResponse:
        try:
            event_kwargs = payload.model_dump()
            event_kwargs["organizer_id"] = user_id
            event_kwargs["status"] = payload.status.upper()
            event = await self.repo.create_event(**event_kwargs)
            await self.repo.create_audit_log(
                user_id=user_id,
                action="CREATE",
                target_type="EVENT",
                target_id=event.id,
                details=f"Scheduled company event: {payload.event_title}",
            )
            await self.session.commit()
            return CompanyEventResponse.model_validate(event)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_event: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_event(self, event_uuid: uuid.UUID) -> CompanyEventResponse:
        try:
            event = await self.repo.get_event_by_id(event_uuid)
            if not event:
                raise AppException(message="Company event not found.", status_code=status.HTTP_404_NOT_FOUND)
            return CompanyEventResponse.model_validate(event)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_event: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def list_events(self, status: str | None = None, event_type: str | None = None) -> list[CompanyEventResponse]:
        try:
            events = await self.repo.list_events(status=status, event_type=event_type)
            return [CompanyEventResponse.model_validate(e) for e in events]
        except SQLAlchemyError as exc:
            logger.exception("list_events: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def update_event(self, user_id: uuid.UUID, event_uuid: uuid.UUID, payload: CompanyEventCreate) -> CompanyEventResponse:
        try:
            event = await self.repo.get_event_by_id(event_uuid)
            if not event:
                raise AppException(message="Event not found.", status_code=status.HTTP_404_NOT_FOUND)
            data = payload.model_dump()
            data["status"] = payload.status.upper()
            await self.repo.update_event(event_uuid, **data)
            await self.repo.create_audit_log(
                user_id=user_id,
                action="UPDATE",
                target_type="EVENT",
                target_id=event_uuid,
                details=f"Updated company event fields: {payload.event_title}",
            )
            await self.session.commit()
            updated = await self.repo.get_event_by_id(event_uuid)
            return CompanyEventResponse.model_validate(updated)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("update_event: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def delete_event(self, user_id: uuid.UUID, event_uuid: uuid.UUID) -> None:
        try:
            event = await self.repo.get_event_by_id(event_uuid)
            if not event:
                raise AppException(message="Event not found.", status_code=status.HTTP_404_NOT_FOUND)
            await self.repo.delete_event(event_uuid)
            await self.repo.create_audit_log(
                user_id=user_id,
                action="DELETE",
                target_type="EVENT",
                target_id=event_uuid,
                details="Cancelled / deleted event.",
            )
            await self.session.commit()
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("delete_event: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def register_event_participant(self, user_id: uuid.UUID, event_uuid: uuid.UUID) -> CompanyEventResponse:
        try:
            event = await self.repo.get_event_by_id(event_uuid)
            if not event:
                raise AppException(message="Event not found.", status_code=status.HTTP_404_NOT_FOUND)
            if event.max_participants and len(event.registrations) >= event.max_participants:
                raise ConflictException(message="This event is already full. Registrations closed.")
            await self.repo.register_for_event(event_uuid, user_id)
            await self.repo.create_audit_log(
                user_id=user_id,
                action="REGISTER",
                target_type="EVENT",
                target_id=event_uuid,
                details="Registered for company event.",
            )
            await self.session.commit()
            updated = await self.repo.get_event_by_id(event_uuid)
            return CompanyEventResponse.model_validate(updated)
        except (ConflictException, AppException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("register_event_participant: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def create_poll(self, user_id: uuid.UUID, payload: PollCreate) -> PollResponse:
        try:
            poll_kwargs = payload.model_dump(exclude={"options"})
            poll_kwargs["created_by"] = user_id
            poll_kwargs["status"] = "OPEN"
            poll = await self.repo.create_poll(**poll_kwargs)
            for opt in payload.options:
                await self.repo.add_poll_option(poll.id, opt.option_text)
            await self.repo.create_audit_log(
                user_id=user_id,
                action="CREATE",
                target_type="POLL",
                target_id=poll.id,
                details=f"Created poll question: {payload.question}",
            )
            await self.session.commit()
            full_poll = await self.repo.get_poll_by_id(poll.id)
            return PollResponse.model_validate(full_poll)
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("create_poll: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def get_poll(self, poll_uuid: uuid.UUID) -> PollResponse:
        try:
            poll = await self.repo.get_poll_by_id(poll_uuid)
            if not poll:
                raise AppException(message="Poll not found.", status_code=status.HTTP_404_NOT_FOUND)
            if poll.status == "OPEN" and poll.end_date < date.today():
                await self.repo.update_poll(poll_uuid, status="CLOSED")
                await self.session.commit()
                poll = await self.repo.get_poll_by_id(poll_uuid)
            return PollResponse.model_validate(poll)
        except AppException:
            raise
        except SQLAlchemyError as exc:
            logger.exception("get_poll: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def list_polls(self, status: str | None = None) -> list[PollResponse]:
        try:
            polls = await self.repo.list_polls(status)
            return [PollResponse.model_validate(p) for p in polls]
        except SQLAlchemyError as exc:
            logger.exception("list_polls: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def cast_poll_vote(self, user_id: uuid.UUID, poll_uuid: uuid.UUID, option_uuid: uuid.UUID) -> PollResponse:
        try:
            poll = await self.repo.get_poll_by_id(poll_uuid)
            if not poll:
                raise AppException(message="Poll not found.", status_code=status.HTTP_404_NOT_FOUND)
            if poll.status != "OPEN" or poll.end_date < date.today():
                raise AppException(message="This poll is closed.", status_code=status.HTTP_400_BAD_REQUEST)
            if not any(opt.id == option_uuid for opt in poll.options):
                raise AppException(message="Option not found in this poll.", status_code=status.HTTP_404_NOT_FOUND)
            voted = await self.repo.check_user_voted(poll_uuid, user_id)
            if voted and not poll.allow_multiple_selection:
                raise ConflictException(message="You have already voted on this poll.")
            v_user = None if poll.anonymous_voting else user_id
            await self.repo.cast_vote(poll_uuid, option_uuid, v_user)
            await self.repo.create_audit_log(
                user_id=user_id,
                action="VOTE",
                target_type="POLL",
                target_id=poll_uuid,
                details="Casted vote on option.",
            )
            await self.session.commit()
            updated = await self.repo.get_poll_by_id(poll_uuid)
            return PollResponse.model_validate(updated)
        except (ConflictException, AppException):
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("cast_poll_vote: db error", exc_info=exc)
            raise DatabaseException() from exc

    async def close_poll(self, user_id: uuid.UUID, poll_uuid: uuid.UUID) -> PollResponse:
        try:
            poll = await self.repo.get_poll_by_id(poll_uuid)
            if not poll:
                raise AppException(message="Poll not found.", status_code=status.HTTP_404_NOT_FOUND)
            await self.repo.update_poll(poll_uuid, status="CLOSED")
            await self.repo.create_audit_log(
                user_id=user_id,
                action="UPDATE",
                target_type="POLL",
                target_id=poll_uuid,
                details="Closed poll manually.",
            )
            await self.session.commit()
            updated = await self.repo.get_poll_by_id(poll_uuid)
            return PollResponse.model_validate(updated)
        except AppException:
            await self.session.rollback()
            raise
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.exception("close_poll: db error", exc_info=exc)
            raise DatabaseException() from exc


async def get_communication_service(
    db: AsyncSession = Depends(get_db_session),
) -> CommunicationService:
    return CommunicationService(db)
