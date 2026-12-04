"""Communication repository with audience authorization, pagination, read/ack sync, attachments, and audit logs."""

from __future__ import annotations

from datetime import date, datetime, timezone
import uuid
from typing import Any, Iterable, Sequence

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.communication import (
    Announcement,
    AnnouncementAcknowledgment,
    AnnouncementAttachment,
    AnnouncementAuditLog,
    AnnouncementCategory,
    AnnouncementRead,
    CompanyEvent,
    CompanyNews,
    EventRegistration,
    NotificationCenter,
    Poll,
    PollOption,
    PollVote,
)
from app.models.company import Branch
from app.models.department import Department
from app.models.employee import Employee
from app.models.manager import Manager
from app.models.user import User


def _norm_token(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip().lower()
    return s or None


def _norm_token_set(values: Iterable[Any] | None) -> set[str]:
    result: set[str] = set()
    if not values:
        return result
    for item in values:
        tok = _norm_token(item)
        if tok:
            result.add(tok)
    return result


def build_viewer_match_tokens(
    *,
    user_id: uuid.UUID | None = None,
    employee_id: uuid.UUID | None = None,
    department: str | None = None,
    department_id: uuid.UUID | None = None,
    branch: str | None = None,
    branch_id: uuid.UUID | None = None,
    work_location: str | None = None,
    designation: str | None = None,
    role: str | None = None,
    extra_roles: Iterable[str] | None = None,
    team: str | None = None,
    dept_aliases: dict[str, set[str]] | None = None,
    branch_aliases: dict[str, set[str]] | None = None,
) -> dict[str, set[str]]:
    """Build normalized lowercase token sets for audience matching (names and UUIDs)."""
    dept_tokens = _norm_token_set([department, department_id])
    if dept_aliases:
        for tok in list(dept_tokens):
            dept_tokens.update(dept_aliases.get(tok, set()))

    branch_tokens = _norm_token_set([branch, branch_id])
    if branch_aliases:
        for tok in list(branch_tokens):
            branch_tokens.update(branch_aliases.get(tok, set()))

    location_tokens = _norm_token_set([work_location]) | branch_tokens
    designation_tokens = _norm_token_set([designation])
    role_tokens = _norm_token_set([role, *(extra_roles or [])])
    team_tokens = _norm_token_set([team])
    id_tokens = _norm_token_set([employee_id, user_id])

    return {
        "departments": dept_tokens,
        "branches": branch_tokens,
        "locations": location_tokens,
        "designations": designation_tokens,
        "roles": role_tokens,
        "teams": team_tokens,
        "employee_ids": id_tokens,
    }


def _match_audience_group_dict(group: dict[str, Any], viewer_tokens: dict[str, set[str]]) -> bool:
    """Evaluate a structured group filter object; all populated keys within a group must match."""
    # Support typed group: {"type": "department", "values": [...]}
    if "type" in group and "values" in group:
        gtype = str(group.get("type") or "").strip().lower()
        vals = _norm_token_set(group.get("values") if isinstance(group.get("values"), list) else [group.get("values")])
        if not vals:
            return False
        mapping = {
            "department": "departments",
            "departments": "departments",
            "branch": "branches",
            "branches": "branches",
            "location": "locations",
            "locations": "locations",
            "designation": "designations",
            "designations": "designations",
            "role": "roles",
            "roles": "roles",
            "team": "teams",
            "teams": "teams",
            "employee": "employee_ids",
            "employees": "employee_ids",
            "employee_id": "employee_ids",
            "employee_ids": "employee_ids",
        }
        key = mapping.get(gtype)
        return bool(key and (vals & viewer_tokens.get(key, set())))

    key_map = {
        "departments": "departments",
        "department": "departments",
        "branches": "branches",
        "branch": "branches",
        "locations": "locations",
        "location": "locations",
        "designations": "designations",
        "designation": "designations",
        "roles": "roles",
        "role": "roles",
        "teams": "teams",
        "team": "teams",
        "employee_ids": "employee_ids",
        "employees": "employee_ids",
    }
    matched_any_constraint = False
    for raw_key, token_bucket in key_map.items():
        if raw_key not in group or group[raw_key] in (None, [], ""):
            continue
        matched_any_constraint = True
        raw_val = group[raw_key]
        vals = _norm_token_set(raw_val if isinstance(raw_val, list) else [raw_val])
        if not (vals & viewer_tokens.get(token_bucket, set())):
            return False
    return matched_any_constraint


def announcement_matches_viewer(ann: Any, viewer_tokens: dict[str, set[str]]) -> bool:
    """Canonical authorization check determining whether a viewer matches an announcement audience."""
    vis = str(getattr(ann, "visibility", None) or "ALL_EMPLOYEES").strip().upper()
    if vis == "ALL_EMPLOYEES":
        return True

    depts = _norm_token_set([getattr(ann, "department", None), *(getattr(ann, "target_departments", None) or [])])
    branches = _norm_token_set([getattr(ann, "branch", None), *(getattr(ann, "target_branches", None) or [])])
    designations = _norm_token_set(
        [getattr(ann, "target_designation", None), *(getattr(ann, "target_designations", None) or [])]
    )
    roles = _norm_token_set([getattr(ann, "target_role", None), *(getattr(ann, "target_roles", None) or [])])
    teams = _norm_token_set(getattr(ann, "target_teams", None) or [])
    locations = _norm_token_set(getattr(ann, "target_locations", None) or [])
    emp_ids = _norm_token_set(getattr(ann, "target_employee_ids", None) or [])
    raw_groups = getattr(ann, "audience_groups", None)

    if vis == "DEPARTMENT":
        return bool(depts & viewer_tokens["departments"])
    if vis == "BRANCH":
        return bool(branches & viewer_tokens["branches"])
    if vis == "LOCATION":
        return bool(locations & viewer_tokens["locations"]) or bool(branches & viewer_tokens["branches"])
    if vis == "DESIGNATION":
        return bool(designations & viewer_tokens["designations"])
    if vis == "ROLE":
        return bool(roles & viewer_tokens["roles"])
    if vis == "TEAM":
        return bool(teams & viewer_tokens["teams"])
    if vis == "CUSTOM":
        if emp_ids:
            return bool(emp_ids & viewer_tokens["employee_ids"])
        if isinstance(raw_groups, list):
            return any(
                isinstance(g, dict) and _match_audience_group_dict(g, viewer_tokens) for g in raw_groups
            )
        if isinstance(raw_groups, dict):
            return _match_audience_group_dict(raw_groups, viewer_tokens)
        return False

    if vis == "MULTI":
        group_matched = False
        if isinstance(raw_groups, list):
            group_matched = any(
                isinstance(g, dict) and _match_audience_group_dict(g, viewer_tokens) for g in raw_groups
            )
        elif isinstance(raw_groups, dict):
            group_matched = _match_audience_group_dict(raw_groups, viewer_tokens)
        if group_matched:
            return True

        return bool(
            (depts & viewer_tokens["departments"])
            or (branches & viewer_tokens["branches"])
            or (designations & viewer_tokens["designations"])
            or (roles & viewer_tokens["roles"])
            or (teams & viewer_tokens["teams"])
            or (locations & viewer_tokens["locations"])
            or (emp_ids & viewer_tokens["employee_ids"])
        )

    # Unknown visibility fails closed
    return False


class CommunicationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _ann_not_deleted(self):
        return Announcement.is_deleted.is_(False)

    def _news_active_filter(self):
        return CompanyNews.is_deleted.is_(False)

    async def load_tenant_alias_maps(
        self, company_id: uuid.UUID
    ) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        """Build bidirectional name<->id alias lookups for tenant departments and branches."""
        dept_aliases: dict[str, set[str]] = {}
        branch_aliases: dict[str, set[str]] = {}

        dept_rows = (
            await self.session.execute(
                select(Department.id, Department.department_name, Department.department_code).where(
                    Department.company_id == company_id,
                    Department.is_deleted.is_(False),
                )
            )
        ).all()
        for d_id, d_name, d_code in dept_rows:
            group = _norm_token_set([d_id, d_name, d_code])
            for key in group:
                dept_aliases.setdefault(key, set()).update(group)

        branch_rows = (
            await self.session.execute(
                select(Branch.id, Branch.name, Branch.code).where(
                    Branch.company_id == company_id,
                )
            )
        ).all()
        for b_id, b_name, b_code in branch_rows:
            group = _norm_token_set([b_id, b_name, b_code])
            for key in group:
                branch_aliases.setdefault(key, set()).update(group)

        return dept_aliases, branch_aliases

    # =========================================================================
    # ANNOUNCEMENT CATEGORIES
    # =========================================================================

    async def list_categories(
        self, company_id: uuid.UUID, *, active_only: bool = True
    ) -> list[AnnouncementCategory]:
        stmt = select(AnnouncementCategory).where(AnnouncementCategory.company_id == company_id)
        if active_only:
            stmt = stmt.where(AnnouncementCategory.is_active.is_(True))
        stmt = stmt.order_by(
            AnnouncementCategory.sort_order.asc(), AnnouncementCategory.name.asc()
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_category_by_id(
        self, company_id: uuid.UUID, category_id: uuid.UUID
    ) -> AnnouncementCategory | None:
        return (
            await self.session.execute(
                select(AnnouncementCategory).where(
                    AnnouncementCategory.company_id == company_id,
                    AnnouncementCategory.id == category_id,
                )
            )
        ).scalar_one_or_none()

    async def get_category_by_name_or_slug(
        self, company_id: uuid.UUID, value: str
    ) -> AnnouncementCategory | None:
        norm = value.strip().lower()
        if not norm:
            return None
        return (
            await self.session.execute(
                select(AnnouncementCategory).where(
                    AnnouncementCategory.company_id == company_id,
                    or_(
                        func.lower(AnnouncementCategory.name) == norm,
                        func.lower(AnnouncementCategory.slug) == norm,
                    ),
                )
            )
        ).scalar_one_or_none()

    async def create_category(self, **kwargs: Any) -> AnnouncementCategory:
        obj = AnnouncementCategory(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def update_category(self, category_id: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(AnnouncementCategory)
            .where(AnnouncementCategory.id == category_id)
            .values(**kwargs)
        )

    async def delete_category(self, company_id: uuid.UUID, category_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(AnnouncementCategory).where(
                AnnouncementCategory.company_id == company_id,
                AnnouncementCategory.id == category_id,
            )
        )

    # =========================================================================
    # ANNOUNCEMENTS CRUD & TARGETED QUERIES
    # =========================================================================

    async def create_announcement(self, **kwargs: Any) -> Announcement:
        obj = Announcement(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_announcement_by_id(
        self, ann_uuid: uuid.UUID, company_id: uuid.UUID | None = None
    ) -> Announcement | None:
        filters = [Announcement.id == ann_uuid, self._ann_not_deleted()]
        if company_id is not None:
            filters.append(Announcement.company_id == company_id)
        result = await self.session.execute(select(Announcement).where(*filters))
        return result.scalar_one_or_none()

    async def _resolve_authorized_announcement_ids(
        self,
        *,
        company_id: uuid.UUID,
        viewer_tokens: dict[str, set[str]] | None,
        for_management: bool,
        management_team_scoped: bool,
        manager_user_id: uuid.UUID | None,
        active_only: bool,
        now_utc: datetime,
        org_today: date,
    ) -> set[uuid.UUID]:
        """Compute authorized announcement IDs cleanly separated from user query filters."""
        stmt = select(
            Announcement.id,
            Announcement.visibility,
            Announcement.department,
            Announcement.branch,
            Announcement.target_role,
            Announcement.target_designation,
            Announcement.target_employee_ids,
            Announcement.target_departments,
            Announcement.target_branches,
            Announcement.target_designations,
            Announcement.target_roles,
            Announcement.target_teams,
            Announcement.target_locations,
            Announcement.audience_groups,
            Announcement.created_by,
        ).where(
            Announcement.company_id == company_id,
            self._ann_not_deleted(),
        )

        if active_only:
            stmt = stmt.where(
                Announcement.status == "PUBLISHED",
                or_(
                    and_(Announcement.publish_at.is_not(None), Announcement.publish_at <= now_utc),
                    and_(Announcement.publish_at.is_(None), Announcement.publish_date <= org_today),
                ),
                or_(
                    and_(Announcement.expires_at.is_not(None), Announcement.expires_at > now_utc),
                    and_(
                        Announcement.expires_at.is_(None),
                        or_(
                            Announcement.expiry_date.is_(None),
                            Announcement.expiry_date >= org_today,
                        ),
                    ),
                ),
            )

        if for_management and not active_only:
            if management_team_scoped and manager_user_id is not None:
                stmt = stmt.where(Announcement.created_by == manager_user_id)
                rows = (await self.session.execute(stmt)).all()
                return {row.id for row in rows}
            rows = (await self.session.execute(stmt)).all()
            return {row.id for row in rows}

        # Non-management / feed view: evaluate canonical audience authorization
        rows = (await self.session.execute(stmt)).all()
        if viewer_tokens is None:
            return set()
        return {row.id for row in rows if announcement_matches_viewer(row, viewer_tokens)}

    def _build_query_filter_conditions(
        self,
        *,
        company_id: uuid.UUID,
        authorized_ids: set[uuid.UUID],
        now_utc: datetime,
        org_today: date,
        status: str | None = None,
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
        read_ids: set[uuid.UUID] | None = None,
        is_read: bool | None = None,
        acked_versions_map: dict[uuid.UUID, int] | None = None,
        pending_acknowledgment: bool | None = None,
        dept_aliases: dict[str, set[str]] | None = None,
        branch_aliases: dict[str, set[str]] | None = None,
    ) -> list[Any]:
        if not authorized_ids:
            return [Announcement.id == uuid.UUID(int=0)]

        filters: list[Any] = [
            Announcement.company_id == company_id,
            self._ann_not_deleted(),
            Announcement.id.in_(list(authorized_ids)),
        ]

        expired_window = or_(
            and_(Announcement.expires_at.is_not(None), Announcement.expires_at <= now_utc),
            and_(
                Announcement.expires_at.is_(None),
                Announcement.expiry_date.is_not(None),
                Announcement.expiry_date < org_today,
            ),
        )

        if status:
            norm_status = status.strip().upper()
            if norm_status == "EXPIRED":
                filters.append(
                    or_(
                        Announcement.status == "EXPIRED",
                        and_(Announcement.status == "PUBLISHED", expired_window),
                    )
                )
            elif norm_status == "PUBLISHED":
                filters.append(Announcement.status == "PUBLISHED")
                filters.append(~expired_window)
            elif norm_status != "ALL":
                filters.append(Announcement.status == norm_status)
        elif not include_archived:
            filters.append(Announcement.status != "ARCHIVED")

        if category and category.strip():
            cat_val = category.strip()
            try:
                cat_uuid = uuid.UUID(cat_val)
                filters.append(
                    or_(
                        Announcement.category_id == cat_uuid,
                        func.lower(Announcement.category) == cat_val.lower(),
                    )
                )
            except ValueError:
                filters.append(func.lower(Announcement.category) == cat_val.lower())

        if priority and priority.strip():
            filters.append(Announcement.priority == priority.strip().upper())

        if creator_id is not None:
            filters.append(Announcement.created_by == creator_id)

        if is_pinned is not None:
            filters.append(Announcement.is_pinned.is_(is_pinned))

        if date_from is not None:
            filters.append(Announcement.publish_date >= date_from)

        if date_to is not None:
            filters.append(Announcement.publish_date <= date_to)

        if search and search.strip():
            pattern = f"%{search.strip()}%"
            filters.append(
                or_(
                    Announcement.title.ilike(pattern),
                    Announcement.description.ilike(pattern),
                    Announcement.summary.ilike(pattern),
                    Announcement.category.ilike(pattern),
                )
            )

        if is_read is True:
            if not read_ids:
                return [Announcement.id == uuid.UUID(int=0)]
            filters.append(Announcement.id.in_(list(read_ids)))
        elif is_read is False:
            if read_ids:
                filters.append(~Announcement.id.in_(list(read_ids)))

        if pending_acknowledgment is True:
            filters.append(Announcement.require_acknowledgment.is_(True))
            if acked_versions_map:
                # Filter out announcements already acknowledged at current version
                acked_pairs = [
                    and_(Announcement.id == ann_id, Announcement.version <= ack_ver)
                    for ann_id, ack_ver in acked_versions_map.items()
                ]
                if acked_pairs:
                    filters.append(~or_(*acked_pairs))

        # Department/branch user filters are applied via post-SQL matching ONLY if JSONB array overlap
        # is also needed across dialects (checked cleanly alongside scalar ILIKE below).
        _ = department, branch, dept_aliases, branch_aliases
        return filters

    @staticmethod
    def _matches_user_dept_branch_filter(
        ann: Announcement,
        *,
        department_filter: str | None,
        branch_filter: str | None,
        dept_aliases: dict[str, set[str]],
        branch_aliases: dict[str, set[str]],
    ) -> bool:
        if department_filter and department_filter.strip():
            wanted = _norm_token_set([department_filter])
            for tok in list(wanted):
                wanted.update(dept_aliases.get(tok, set()))
            ann_depts = _norm_token_set([ann.department, *(ann.target_departments or [])])
            if not (ann_depts & wanted):
                return False

        if branch_filter and branch_filter.strip():
            wanted_b = _norm_token_set([branch_filter])
            for tok in list(wanted_b):
                wanted_b.update(branch_aliases.get(tok, set()))
            ann_branches = _norm_token_set([ann.branch, *(ann.target_branches or [])])
            if not (ann_branches & wanted_b):
                return False

        return True

    def _order_by_clauses(self, sort_by: str | None, sort_order: str | None) -> list[Any]:
        sort_key = (sort_by or "pinned_first").strip().lower()
        desc_dir = (sort_order or "desc").strip().lower() != "asc"
        effective_ts = func.coalesce(
            Announcement.published_at, Announcement.publish_at, Announcement.created_at
        )

        if sort_key == "priority":
            prio_rank = case(
                (Announcement.priority == "URGENT", 4),
                (Announcement.priority == "HIGH", 3),
                (Announcement.priority == "MEDIUM", 2),
                else_=1,
            )
            return [
                prio_rank.desc() if desc_dir else prio_rank.asc(),
                Announcement.is_pinned.desc(),
                effective_ts.desc(),
            ]
        if sort_key == "title":
            return [
                func.lower(Announcement.title).desc()
                if desc_dir
                else func.lower(Announcement.title).asc()
            ]
        if sort_key == "publish_at" or sort_key == "newest" or sort_key == "oldest":
            if sort_key == "oldest":
                return [effective_ts.asc(), Announcement.created_at.asc()]
            return [
                effective_ts.desc() if desc_dir else effective_ts.asc(),
                Announcement.created_at.desc(),
            ]
        # Default: pinned first, then newest effective publication timestamp
        return [
            Announcement.is_pinned.desc(),
            Announcement.pinned_at.desc().nulls_last(),
            effective_ts.desc(),
            Announcement.created_at.desc(),
        ]

    async def list_announcements_paginated(
        self,
        *,
        company_id: uuid.UUID,
        viewer_user_id: uuid.UUID | None,
        viewer_tokens: dict[str, set[str]] | None,
        for_management: bool = False,
        management_team_scoped: bool = False,
        manager_user_id: uuid.UUID | None = None,
        active_only: bool = True,
        now_utc: datetime | None = None,
        org_today: date | None = None,
        status: str | None = None,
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
    ) -> tuple[list[Announcement], int]:
        now_val = now_utc or datetime.now(timezone.utc)
        today_val = org_today or now_val.date()
        dept_aliases, branch_aliases = await self.load_tenant_alias_maps(company_id)

        authorized_ids = await self._resolve_authorized_announcement_ids(
            company_id=company_id,
            viewer_tokens=viewer_tokens,
            for_management=for_management,
            management_team_scoped=management_team_scoped,
            manager_user_id=manager_user_id,
            active_only=active_only,
            now_utc=now_val,
            org_today=today_val,
        )
        if not authorized_ids:
            return [], 0

        read_ids: set[uuid.UUID] | None = None
        if is_read is not None and viewer_user_id is not None:
            read_ids = await self.get_user_read_announcement_ids(company_id, viewer_user_id)

        acked_map: dict[uuid.UUID, int] | None = None
        if pending_acknowledgment is True and viewer_user_id is not None:
            acked_map = await self.get_user_acknowledged_versions(company_id, viewer_user_id)

        filters = self._build_query_filter_conditions(
            company_id=company_id,
            authorized_ids=authorized_ids,
            now_utc=now_val,
            org_today=today_val,
            status=status,
            include_archived=include_archived,
            category=category,
            priority=priority,
            department=department,
            branch=branch,
            creator_id=creator_id,
            date_from=date_from,
            date_to=date_to,
            is_pinned=is_pinned,
            search=search,
            read_ids=read_ids,
            is_read=is_read,
            acked_versions_map=acked_map,
            pending_acknowledgment=pending_acknowledgment,
            dept_aliases=dept_aliases,
            branch_aliases=branch_aliases,
        )

        order_clauses = self._order_by_clauses(sort_by, sort_order)

        # When department or branch UI filter is active, evaluate JSONB/singular array match cleanly
        if (department and department.strip()) or (branch and branch.strip()):
            all_rows = list(
                (
                    await self.session.execute(
                        select(Announcement).where(*filters).order_by(*order_clauses)
                    )
                )
                .scalars()
                .all()
            )
            filtered = [
                row
                for row in all_rows
                if self._matches_user_dept_branch_filter(
                    row,
                    department_filter=department,
                    branch_filter=branch,
                    dept_aliases=dept_aliases,
                    branch_aliases=branch_aliases,
                )
            ]
            total = len(filtered)
            offset = max(0, (page - 1) * limit)
            return filtered[offset : offset + limit], total

        total = int(
            (await self.session.execute(select(func.count(Announcement.id)).where(*filters))).scalar()
            or 0
        )
        if total == 0:
            return [], 0

        offset = max(0, (page - 1) * limit)
        rows = list(
            (
                await self.session.execute(
                    select(Announcement)
                    .where(*filters)
                    .order_by(*order_clauses)
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        return rows, total

    async def list_announcements(
        self,
        status: str | None = None,
        priority: str | None = None,
        department: str | None = None,
        branch: str | None = None,
        search: str | None = None,
        is_pinned: bool | None = None,
        limit: int = 20,
        offset: int = 0,
        company_id: uuid.UUID | None = None,
        viewer_id: uuid.UUID | None = None,
        viewer_role: str | None = None,
        active_only: bool = False,
        ann_uuid: uuid.UUID | None = None,
    ) -> list[Announcement]:
        """Backward-compatible wrapper preserving strict audience authorization & user filters."""
        if company_id is None:
            return []
        if ann_uuid is not None:
            item = await self.get_announcement_by_id(ann_uuid, company_id=company_id)
            return [item] if item else []

        viewer_tokens = None
        if viewer_id is not None:
            emp = (
                await self.session.execute(
                    select(Employee).where(
                        Employee.company_id == company_id,
                        Employee.user_id == viewer_id,
                        Employee.is_deleted.is_(False),
                    )
                )
            ).scalar_one_or_none()
            dept_aliases, branch_aliases = await self.load_tenant_alias_maps(company_id)
            viewer_tokens = build_viewer_match_tokens(
                user_id=viewer_id,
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

        page = (offset // max(limit, 1)) + 1
        rows, _ = await self.list_announcements_paginated(
            company_id=company_id,
            viewer_user_id=viewer_id,
            viewer_tokens=viewer_tokens,
            for_management=not active_only and viewer_tokens is None,
            active_only=active_only,
            status=status,
            priority=priority,
            department=department,
            branch=branch,
            is_pinned=is_pinned,
            search=search,
            page=page,
            limit=limit,
        )
        return rows

    async def count_announcements(
        self,
        status: str | None = None,
        priority: str | None = None,
        department: str | None = None,
        branch: str | None = None,
        search: str | None = None,
        *,
        company_id: uuid.UUID | None = None,
        viewer_id: uuid.UUID | None = None,
        viewer_tokens: dict[str, set[str]] | None = None,
        active_only: bool = False,
        for_management: bool = False,
        management_team_scoped: bool = False,
        manager_user_id: uuid.UUID | None = None,
    ) -> int:
        if company_id is None:
            return 0
        _, total = await self.list_announcements_paginated(
            company_id=company_id,
            viewer_user_id=viewer_id,
            viewer_tokens=viewer_tokens,
            for_management=for_management,
            management_team_scoped=management_team_scoped,
            manager_user_id=manager_user_id,
            active_only=active_only,
            status=status,
            priority=priority,
            department=department,
            branch=branch,
            search=search,
            page=1,
            limit=1,
        )
        return total

    async def update_announcement(self, ann_uuid: uuid.UUID, **kwargs: Any) -> None:
        kwargs.setdefault("updated_at", datetime.now(timezone.utc))
        await self.session.execute(
            update(Announcement).where(Announcement.id == ann_uuid).values(**kwargs)
        )

    async def soft_delete_announcement(
        self, ann_uuid: uuid.UUID, company_id: uuid.UUID | None = None
    ) -> None:
        filters = [Announcement.id == ann_uuid]
        if company_id is not None:
            filters.append(Announcement.company_id == company_id)
        await self.session.execute(
            update(Announcement)
            .where(*filters)
            .values(
                is_deleted=True,
                deleted_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )

    # =========================================================================
    # READ RECEIPTS, ACKNOWLEDGMENTS & COUNTS
    # =========================================================================

    async def get_user_read_announcement_ids(
        self, company_id: uuid.UUID, user_uuid: uuid.UUID
    ) -> set[uuid.UUID]:
        rows = (
            await self.session.execute(
                select(AnnouncementRead.announcement_id).where(
                    AnnouncementRead.company_id == company_id,
                    AnnouncementRead.user_id == user_uuid,
                )
            )
        ).scalars().all()
        return set(rows)

    async def get_user_read_map(
        self, company_id: uuid.UUID, user_uuid: uuid.UUID, ann_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, datetime]:
        if not ann_ids:
            return {}
        rows = (
            await self.session.execute(
                select(AnnouncementRead.announcement_id, AnnouncementRead.read_at).where(
                    AnnouncementRead.company_id == company_id,
                    AnnouncementRead.user_id == user_uuid,
                    AnnouncementRead.announcement_id.in_(list(ann_ids)),
                )
            )
        ).all()
        return {r[0]: r[1] for r in rows}

    async def get_read_counts_map(
        self, company_id: uuid.UUID, ann_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        if not ann_ids:
            return {}
        rows = (
            await self.session.execute(
                select(AnnouncementRead.announcement_id, func.count(AnnouncementRead.id))
                .where(
                    AnnouncementRead.company_id == company_id,
                    AnnouncementRead.announcement_id.in_(list(ann_ids)),
                )
                .group_by(AnnouncementRead.announcement_id)
            )
        ).all()
        return {r[0]: int(r[1]) for r in rows}

    async def mark_announcement_read(
        self,
        ann_uuid: uuid.UUID,
        user_uuid: uuid.UUID,
        company_id: uuid.UUID | None = None,
    ) -> AnnouncementRead:
        if company_id is None:
            ann = await self.get_announcement_by_id(ann_uuid)
            if ann is None:
                raise ValueError("Announcement not found for read receipt.")
            company_id = ann.company_id

        now_utc = datetime.now(timezone.utc)
        bind = self.session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            stmt = (
                pg_insert(AnnouncementRead)
                .values(
                    id=uuid.uuid4(),
                    company_id=company_id,
                    announcement_id=ann_uuid,
                    user_id=user_uuid,
                    read_at=now_utc,
                )
                .on_conflict_do_nothing(
                    index_elements=["company_id", "announcement_id", "user_id"]
                )
            )
            await self.session.execute(stmt)
            existing = (
                await self.session.execute(
                    select(AnnouncementRead).where(
                        AnnouncementRead.company_id == company_id,
                        AnnouncementRead.announcement_id == ann_uuid,
                        AnnouncementRead.user_id == user_uuid,
                    )
                )
            ).scalar_one()
            return existing

        existing = (
            await self.session.execute(
                select(AnnouncementRead).where(
                    AnnouncementRead.company_id == company_id,
                    AnnouncementRead.announcement_id == ann_uuid,
                    AnnouncementRead.user_id == user_uuid,
                )
            )
        ).scalar_one_or_none()
        if existing:
            return existing
        obj = AnnouncementRead(
            company_id=company_id,
            announcement_id=ann_uuid,
            user_id=user_uuid,
            read_at=now_utc,
        )
        try:
            async with self.session.begin_nested():
                self.session.add(obj)
                await self.session.flush()
            return obj
        except IntegrityError:
            return (
                await self.session.execute(
                    select(AnnouncementRead).where(
                        AnnouncementRead.company_id == company_id,
                        AnnouncementRead.announcement_id == ann_uuid,
                        AnnouncementRead.user_id == user_uuid,
                    )
                )
            ).scalar_one()

    async def mark_many_announcements_read(
        self,
        company_id: uuid.UUID,
        user_uuid: uuid.UUID,
        announcement_ids: Sequence[uuid.UUID],
    ) -> int:
        if not announcement_ids:
            return 0
        already = await self.get_user_read_announcement_ids(company_id, user_uuid)
        missing = [aid for aid in announcement_ids if aid not in already]
        if not missing:
            return 0
        now_utc = datetime.now(timezone.utc)
        bind = self.session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            rows = [
                {
                    "id": uuid.uuid4(),
                    "company_id": company_id,
                    "announcement_id": aid,
                    "user_id": user_uuid,
                    "read_at": now_utc,
                }
                for aid in missing
            ]
            stmt = (
                pg_insert(AnnouncementRead)
                .values(rows)
                .on_conflict_do_nothing(
                    index_elements=["company_id", "announcement_id", "user_id"]
                )
            )
            res = await self.session.execute(stmt)
            return int(res.rowcount or len(missing))

        count = 0
        for aid in missing:
            await self.mark_announcement_read(aid, user_uuid, company_id=company_id)
            count += 1
        return count

    async def mark_announcement_unread(
        self,
        ann_uuid: uuid.UUID,
        user_uuid: uuid.UUID,
        company_id: uuid.UUID | None = None,
    ) -> None:
        filters = [
            AnnouncementRead.announcement_id == ann_uuid,
            AnnouncementRead.user_id == user_uuid,
        ]
        if company_id is not None:
            filters.append(AnnouncementRead.company_id == company_id)
        await self.session.execute(delete(AnnouncementRead).where(*filters))

    async def get_user_acknowledged_versions(
        self, company_id: uuid.UUID, user_uuid: uuid.UUID
    ) -> dict[uuid.UUID, int]:
        rows = (
            await self.session.execute(
                select(
                    AnnouncementAcknowledgment.announcement_id,
                    func.max(AnnouncementAcknowledgment.announcement_version),
                )
                .where(
                    AnnouncementAcknowledgment.company_id == company_id,
                    AnnouncementAcknowledgment.user_id == user_uuid,
                )
                .group_by(AnnouncementAcknowledgment.announcement_id)
            )
        ).all()
        return {r[0]: int(r[1] or 1) for r in rows}

    async def get_user_acknowledgments_map(
        self,
        company_id: uuid.UUID,
        user_uuid: uuid.UUID,
        ann_ids: Sequence[uuid.UUID],
    ) -> dict[tuple[uuid.UUID, int], datetime]:
        if not ann_ids:
            return {}
        rows = (
            await self.session.execute(
                select(
                    AnnouncementAcknowledgment.announcement_id,
                    AnnouncementAcknowledgment.announcement_version,
                    AnnouncementAcknowledgment.acknowledged_at,
                ).where(
                    AnnouncementAcknowledgment.company_id == company_id,
                    AnnouncementAcknowledgment.user_id == user_uuid,
                    AnnouncementAcknowledgment.announcement_id.in_(list(ann_ids)),
                )
            )
        ).all()
        return {(r[0], int(r[1] or 1)): r[2] for r in rows}

    async def get_acknowledgment_counts_map(
        self,
        company_id: uuid.UUID,
        ann_versions: dict[uuid.UUID, int],
    ) -> dict[uuid.UUID, int]:
        if not ann_versions:
            return {}
        rows = (
            await self.session.execute(
                select(
                    AnnouncementAcknowledgment.announcement_id,
                    AnnouncementAcknowledgment.announcement_version,
                    func.count(AnnouncementAcknowledgment.id),
                )
                .where(
                    AnnouncementAcknowledgment.company_id == company_id,
                    AnnouncementAcknowledgment.announcement_id.in_(list(ann_versions.keys())),
                )
                .group_by(
                    AnnouncementAcknowledgment.announcement_id,
                    AnnouncementAcknowledgment.announcement_version,
                )
            )
        ).all()
        counts: dict[uuid.UUID, int] = {}
        for ann_id, ver, cnt in rows:
            if ann_versions.get(ann_id, 1) == int(ver or 1):
                counts[ann_id] = int(cnt)
        return counts

    async def create_acknowledgment(
        self,
        *,
        company_id: uuid.UUID,
        announcement_id: uuid.UUID,
        user_id: uuid.UUID,
        employee_id: uuid.UUID | None,
        version: int,
        note: str | None = None,
    ) -> AnnouncementAcknowledgment:
        read_obj = await self.mark_announcement_read(
            announcement_id, user_id, company_id=company_id
        )
        now_utc = datetime.now(timezone.utc)
        bind = self.session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            stmt = (
                pg_insert(AnnouncementAcknowledgment)
                .values(
                    id=uuid.uuid4(),
                    company_id=company_id,
                    announcement_id=announcement_id,
                    user_id=user_id,
                    employee_id=employee_id,
                    announcement_version=version,
                    read_at=read_obj.read_at,
                    acknowledged_at=now_utc,
                    note=note,
                )
                .on_conflict_do_nothing(
                    constraint="uq_announcement_ack_company_ann_user_ver"
                )
            )
            await self.session.execute(stmt)
            return (
                await self.session.execute(
                    select(AnnouncementAcknowledgment).where(
                        AnnouncementAcknowledgment.company_id == company_id,
                        AnnouncementAcknowledgment.announcement_id == announcement_id,
                        AnnouncementAcknowledgment.user_id == user_id,
                        AnnouncementAcknowledgment.announcement_version == version,
                    )
                )
            ).scalar_one()

        existing = (
            await self.session.execute(
                select(AnnouncementAcknowledgment).where(
                    AnnouncementAcknowledgment.company_id == company_id,
                    AnnouncementAcknowledgment.announcement_id == announcement_id,
                    AnnouncementAcknowledgment.user_id == user_id,
                    AnnouncementAcknowledgment.announcement_version == version,
                )
            )
        ).scalar_one_or_none()
        if existing:
            return existing
        ack = AnnouncementAcknowledgment(
            company_id=company_id,
            announcement_id=announcement_id,
            user_id=user_id,
            employee_id=employee_id,
            announcement_version=version,
            read_at=read_obj.read_at,
            acknowledged_at=now_utc,
            note=note,
        )
        self.session.add(ack)
        await self.session.flush()
        return ack

    async def get_announcement_stats(
        self,
        *,
        company_id: uuid.UUID,
        viewer_user_id: uuid.UUID,
        viewer_tokens: dict[str, set[str]] | None,
        can_manage: bool,
        management_team_scoped: bool,
        now_utc: datetime,
        org_today: date,
    ) -> dict[str, int]:
        """Compute accurate, zero-mock announcement stats respecting RBAC and org timezone."""
        # Stats for active employee view vs authorized management view
        visible_ids = await self._resolve_authorized_announcement_ids(
            company_id=company_id,
            viewer_tokens=viewer_tokens,
            for_management=False,
            management_team_scoped=False,
            manager_user_id=None,
            active_only=True,
            now_utc=now_utc,
            org_today=org_today,
        )

        read_ids = await self.get_user_read_announcement_ids(company_id, viewer_user_id)
        acked_map = await self.get_user_acknowledged_versions(company_id, viewer_user_id)

        unread_count = 0
        pending_ack_count = 0
        if visible_ids:
            vis_rows = (
                await self.session.execute(
                    select(
                        Announcement.id,
                        Announcement.require_acknowledgment,
                        Announcement.version,
                    ).where(
                        Announcement.company_id == company_id,
                        Announcement.id.in_(list(visible_ids)),
                    )
                )
            ).all()
            for row_id, req_ack, ver in vis_rows:
                if row_id not in read_ids:
                    unread_count += 1
                if req_ack and acked_map.get(row_id, 0) < int(ver or 1):
                    pending_ack_count += 1

        if can_manage:
            manage_stmt = select(
                Announcement.id,
                Announcement.status,
                Announcement.is_pinned,
                Announcement.priority,
                Announcement.require_acknowledgment,
                Announcement.publish_at,
                Announcement.publish_date,
                Announcement.expires_at,
                Announcement.expiry_date,
            ).where(
                Announcement.company_id == company_id,
                self._ann_not_deleted(),
            )
            if management_team_scoped:
                manage_stmt = manage_stmt.where(Announcement.created_by == viewer_user_id)
            rows = (await self.session.execute(manage_stmt)).all()
        else:
            if not visible_ids:
                return {
                    "total_count": 0,
                    "published_count": 0,
                    "scheduled_count": 0,
                    "draft_count": 0,
                    "expired_count": 0,
                    "archived_count": 0,
                    "pinned_count": 0,
                    "urgent_count": 0,
                    "unread_count": 0,
                    "pending_acknowledgments_count": 0,
                    "require_acknowledgment_count": 0,
                }
            rows = (
                await self.session.execute(
                    select(
                        Announcement.id,
                        Announcement.status,
                        Announcement.is_pinned,
                        Announcement.priority,
                        Announcement.require_acknowledgment,
                        Announcement.publish_at,
                        Announcement.publish_date,
                        Announcement.expires_at,
                        Announcement.expiry_date,
                    ).where(
                        Announcement.company_id == company_id,
                        Announcement.id.in_(list(visible_ids)),
                    )
                )
            ).all()

        counts = {
            "total_count": 0,
            "published_count": 0,
            "scheduled_count": 0,
            "draft_count": 0,
            "expired_count": 0,
            "archived_count": 0,
            "pinned_count": 0,
            "urgent_count": 0,
            "unread_count": unread_count,
            "pending_acknowledgments_count": pending_ack_count,
            "require_acknowledgment_count": 0,
        }
        for row in rows:
            st = (row.status or "").upper()
            is_expired_window = bool(
                (row.expires_at is not None and row.expires_at <= now_utc)
                or (row.expires_at is None and row.expiry_date is not None and row.expiry_date < org_today)
            )
            effective_st = "EXPIRED" if st == "PUBLISHED" and is_expired_window else st
            if effective_st != "ARCHIVED":
                counts["total_count"] += 1
            if effective_st == "PUBLISHED":
                counts["published_count"] += 1
                if row.is_pinned:
                    counts["pinned_count"] += 1
                if (row.priority or "").upper() == "URGENT":
                    counts["urgent_count"] += 1
                if row.require_acknowledgment:
                    counts["require_acknowledgment_count"] += 1
            elif effective_st == "SCHEDULED":
                counts["scheduled_count"] += 1
            elif effective_st == "DRAFT":
                counts["draft_count"] += 1
            elif effective_st == "EXPIRED":
                counts["expired_count"] += 1
            elif effective_st == "ARCHIVED":
                counts["archived_count"] += 1
        return counts

    # =========================================================================
    # ATTACHMENTS & AUDIT LOGS & BATCH HYDRATION
    # =========================================================================

    async def add_attachment(self, **kwargs: Any) -> AnnouncementAttachment:
        obj = AnnouncementAttachment(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_attachment_by_id(
        self, company_id: uuid.UUID, announcement_id: uuid.UUID, attachment_id: uuid.UUID
    ) -> AnnouncementAttachment | None:
        return (
            await self.session.execute(
                select(AnnouncementAttachment).where(
                    AnnouncementAttachment.company_id == company_id,
                    AnnouncementAttachment.announcement_id == announcement_id,
                    AnnouncementAttachment.id == attachment_id,
                    AnnouncementAttachment.is_deleted.is_(False),
                )
            )
        ).scalar_one_or_none()

    async def list_attachments_map(
        self, company_id: uuid.UUID, ann_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, list[AnnouncementAttachment]]:
        if not ann_ids:
            return {}
        rows = (
            await self.session.execute(
                select(AnnouncementAttachment)
                .where(
                    AnnouncementAttachment.company_id == company_id,
                    AnnouncementAttachment.announcement_id.in_(list(ann_ids)),
                    AnnouncementAttachment.is_deleted.is_(False),
                )
                .order_by(AnnouncementAttachment.created_at.asc())
            )
        ).scalars().all()
        grouped: dict[uuid.UUID, list[AnnouncementAttachment]] = {}
        for row in rows:
            grouped.setdefault(row.announcement_id, []).append(row)
        return grouped

    async def soft_delete_attachment(
        self, company_id: uuid.UUID, attachment_id: uuid.UUID
    ) -> None:
        await self.session.execute(
            update(AnnouncementAttachment)
            .where(
                AnnouncementAttachment.company_id == company_id,
                AnnouncementAttachment.id == attachment_id,
            )
            .values(is_deleted=True, deleted_at=datetime.now(timezone.utc))
        )

    async def create_announcement_audit_log(
        self,
        *,
        company_id: uuid.UUID,
        announcement_id: uuid.UUID,
        actor_user_id: uuid.UUID | None,
        action: str,
        previous_status: str | None = None,
        updated_status: str | None = None,
        changed_fields: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> AnnouncementAuditLog:
        obj = AnnouncementAuditLog(
            company_id=company_id,
            announcement_id=announcement_id,
            actor_user_id=actor_user_id,
            action=action,
            previous_status=previous_status,
            updated_status=updated_status,
            changed_fields=changed_fields,
            request_id=request_id,
        )
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def list_announcement_audit_logs(
        self, company_id: uuid.UUID, announcement_id: uuid.UUID
    ) -> list[AnnouncementAuditLog]:
        return list(
            (
                await self.session.execute(
                    select(AnnouncementAuditLog)
                    .where(
                        AnnouncementAuditLog.company_id == company_id,
                        AnnouncementAuditLog.announcement_id == announcement_id,
                    )
                    .order_by(AnnouncementAuditLog.created_at.desc())
                )
            )
            .scalars()
            .all()
        )

    async def load_publisher_profiles(
        self, company_id: uuid.UUID, user_ids: Iterable[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, Any]]:
        """Batch-load publisher names, designations, and avatars without N+1 queries."""
        ids = list({uid for uid in user_ids if uid})
        if not ids:
            return {}

        profiles: dict[uuid.UUID, dict[str, Any]] = {}

        # 1. Employee profiles first
        emp_rows = (
            await self.session.execute(
                select(
                    Employee.user_id,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.designation,
                    Employee.profile_photo_url,
                ).where(
                    Employee.company_id == company_id,
                    Employee.user_id.in_(ids),
                    Employee.is_deleted.is_(False),
                )
            )
        ).all()
        for uid, fn, ln, desig, photo in emp_rows:
            if uid:
                full = f"{fn or ''} {ln or ''}".strip()
                if full:
                    profiles[uid] = {
                        "id": uid,
                        "name": full,
                        "designation": desig,
                        "profile_photo_url": photo,
                    }

        # 2. Manager profiles for any missing users
        missing_for_mgr = [uid for uid in ids if uid not in profiles]
        if missing_for_mgr:
            mgr_rows = (
                await self.session.execute(
                    select(
                        Manager.user_id,
                        Manager.first_name,
                        Manager.last_name,
                        Manager.designation,
                        Manager.profile_photo_url,
                    ).where(
                        Manager.company_id == company_id,
                        Manager.user_id.in_(missing_for_mgr),
                        Manager.is_deleted.is_(False),
                    )
                )
            ).all()
            for uid, fn, ln, desig, photo in mgr_rows:
                if uid:
                    full = f"{fn or ''} {ln or ''}".strip()
                    if full:
                        profiles[uid] = {
                            "id": uid,
                            "name": full,
                            "designation": desig,
                            "profile_photo_url": photo,
                        }

        # 3. Fallback to User account name (never return raw UUID)
        missing_for_user = [uid for uid in ids if uid not in profiles]
        if missing_for_user:
            user_rows = (
                await self.session.execute(
                    select(User.id, User.name, User.email, User.role).where(
                        User.company_id == company_id,
                        User.id.in_(missing_for_user),
                    )
                )
            ).all()
            for uid, uname, email, urole in user_rows:
                display = (uname or "").strip()
                if not display and email:
                    display = str(email).split("@", 1)[0].replace(".", " ").title()
                profiles[uid] = {
                    "id": uid,
                    "name": display or "HR Administrator",
                    "designation": (urole or "").replace("_", " ").title() or None,
                    "profile_photo_url": None,
                }

        for uid in ids:
            profiles.setdefault(
                uid,
                {
                    "id": uid,
                    "name": "Organization Publisher",
                    "designation": None,
                    "profile_photo_url": None,
                },
            )
        return profiles

    async def compute_eligible_employees(
        self, company_id: uuid.UUID, ann: Any
    ) -> list[Employee]:
        """Compute active tenant employees authorized to see a given announcement."""
        dept_aliases, branch_aliases = await self.load_tenant_alias_maps(company_id)
        emps = list(
            (
                await self.session.execute(
                    select(Employee)
                    .where(
                        Employee.company_id == company_id,
                        Employee.is_deleted.is_(False),
                        Employee.is_active.is_(True),
                    )
                    .order_by(Employee.first_name.asc(), Employee.last_name.asc())
                )
            )
            .scalars()
            .all()
        )
        matched: list[Employee] = []
        for emp in emps:
            tokens = build_viewer_match_tokens(
                user_id=emp.user_id,
                employee_id=emp.id,
                department=emp.department,
                department_id=emp.department_id,
                branch=emp.branch,
                branch_id=emp.branch_id,
                work_location=emp.work_location,
                designation=emp.designation,
                role=emp.role,
                team=emp.team,
                dept_aliases=dept_aliases,
                branch_aliases=branch_aliases,
            )
            if announcement_matches_viewer(ann, tokens):
                matched.append(emp)
        return matched

    # =========================================================================
    # LEGACY COMPANY NEWS, EVENTS, POLLS, AUDIT LOG (PRESERVED)
    # =========================================================================

    async def create_news(self, **kwargs: Any) -> CompanyNews:
        obj = CompanyNews(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_news_by_id(self, news_uuid: uuid.UUID) -> CompanyNews | None:
        result = await self.session.execute(
            select(CompanyNews).where(and_(CompanyNews.id == news_uuid, self._news_active_filter()))
        )
        return result.scalar_one_or_none()

    async def list_news(
        self,
        status: str | None = None,
        category: str | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[CompanyNews]:
        stmt = select(CompanyNews).where(self._news_active_filter())

        if status:
            stmt = stmt.where(CompanyNews.status == status.upper())
        if category:
            stmt = stmt.where(CompanyNews.category == category)
        if search:
            pattern = f"%{search}%"
            stmt = stmt.where(
                or_(
                    CompanyNews.headline.ilike(pattern),
                    CompanyNews.summary.ilike(pattern),
                )
            )

        stmt = stmt.order_by(CompanyNews.publish_date.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_news(
        self,
        status: str | None = None,
        category: str | None = None,
        search: str | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(CompanyNews).where(self._news_active_filter())

        if status:
            stmt = stmt.where(CompanyNews.status == status.upper())
        if category:
            stmt = stmt.where(CompanyNews.category == category)
        if search:
            pattern = f"%{search}%"
            stmt = stmt.where(
                or_(
                    CompanyNews.headline.ilike(pattern),
                    CompanyNews.summary.ilike(pattern),
                )
            )

        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def update_news(self, news_uuid: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(CompanyNews).where(CompanyNews.id == news_uuid).values(**kwargs)
        )

    async def soft_delete_news(self, news_uuid: uuid.UUID) -> None:
        await self.session.execute(
            update(CompanyNews)
            .where(CompanyNews.id == news_uuid)
            .values(is_deleted=True, deleted_at=func.now())
        )

    async def increment_news_views(self, news_uuid: uuid.UUID) -> None:
        await self.session.execute(
            update(CompanyNews)
            .where(CompanyNews.id == news_uuid)
            .values(views_count=CompanyNews.views_count + 1)
        )

    async def create_event(self, **kwargs: Any) -> CompanyEvent:
        obj = CompanyEvent(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_event_by_id(self, event_uuid: uuid.UUID) -> CompanyEvent | None:
        result = await self.session.execute(
            select(CompanyEvent)
            .where(CompanyEvent.id == event_uuid)
            .options(selectinload(CompanyEvent.registrations))
        )
        return result.scalar_one_or_none()

    async def list_events(
        self,
        status: str | None = None,
        event_type: str | None = None,
        start_date: date | None = None,
        limit: int = 50,
    ) -> list[CompanyEvent]:
        stmt = select(CompanyEvent)
        if status:
            stmt = stmt.where(CompanyEvent.status == status.upper())
        if event_type:
            stmt = stmt.where(CompanyEvent.event_type == event_type)
        if start_date:
            stmt = stmt.where(CompanyEvent.start_date >= start_date)

        stmt = stmt.order_by(CompanyEvent.start_date.asc()).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def update_event(self, event_uuid: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(CompanyEvent).where(CompanyEvent.id == event_uuid).values(**kwargs)
        )

    async def delete_event(self, event_uuid: uuid.UUID) -> None:
        await self.session.execute(
            delete(CompanyEvent).where(CompanyEvent.id == event_uuid)
        )

    async def register_for_event(self, event_uuid: uuid.UUID, user_uuid: uuid.UUID) -> EventRegistration:
        result = await self.session.execute(
            select(EventRegistration).where(
                and_(
                    EventRegistration.event_id == event_uuid,
                    EventRegistration.user_id == user_uuid,
                )
            )
        )
        existing = result.scalar_one_or_none()
        if existing:
            return existing
        obj = EventRegistration(event_id=event_uuid, user_id=user_uuid)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def create_poll(self, **kwargs: Any) -> Poll:
        obj = Poll(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def add_poll_option(self, poll_uuid: uuid.UUID, option_text: str) -> PollOption:
        obj = PollOption(poll_id=poll_uuid, option_text=option_text)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_poll_by_id(self, poll_uuid: uuid.UUID) -> Poll | None:
        result = await self.session.execute(
            select(Poll)
            .where(Poll.id == poll_uuid)
            .options(
                selectinload(Poll.options),
                selectinload(Poll.votes).selectinload(PollVote.option),
            )
        )
        return result.scalar_one_or_none()

    async def list_polls(self, status: str | None = None, limit: int = 50) -> list[Poll]:
        stmt = select(Poll).options(selectinload(Poll.options))
        if status:
            stmt = stmt.where(Poll.status == status.upper())
        stmt = stmt.order_by(Poll.end_date.desc()).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def update_poll(self, poll_uuid: uuid.UUID, **kwargs: Any) -> None:
        await self.session.execute(
            update(Poll).where(Poll.id == poll_uuid).values(**kwargs)
        )

    async def delete_poll(self, poll_uuid: uuid.UUID) -> None:
        await self.session.execute(
            delete(Poll).where(Poll.id == poll_uuid)
        )

    async def cast_vote(self, poll_uuid: uuid.UUID, option_uuid: uuid.UUID, user_uuid: uuid.UUID | None = None) -> PollVote:
        obj = PollVote(poll_id=poll_uuid, option_id=option_uuid, user_id=user_uuid)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def check_user_voted(self, poll_uuid: uuid.UUID, user_uuid: uuid.UUID) -> bool:
        result = await self.session.execute(
            select(PollVote).where(
                and_(
                    PollVote.poll_id == poll_uuid,
                    PollVote.user_id == user_uuid,
                )
            )
        )
        return result.scalars().first() is not None

    async def create_notification(self, **kwargs: Any) -> NotificationCenter:
        obj = NotificationCenter(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def create_audit_log(self, **kwargs: Any) -> Any:
        from app.models.communication import CommunicationAuditLog

        obj = CommunicationAuditLog(**kwargs)
        self.session.add(obj)
        await self.session.flush()
        return obj
