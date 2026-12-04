"""Read-only AI Assistant HR tools package and shared query/scoping utilities."""

from __future__ import annotations

import math
import uuid
from datetime import date, datetime, timezone
from typing import Any, Optional, Sequence, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.models.employee import Employee
from app.services.ai_assistant.schemas import (
    AISecurityContextProtocol,
    PaginationMeta,
    ToolChart,
    ToolCitation,
    ToolExecutionOutput,
    ToolTable,
)

TModel = TypeVar("TModel", bound=BaseModel)

# Safe non-PII columns on Employee (never triggers EncryptedString decryption or exposes secrets)
SAFE_EMPLOYEE_COLUMNS = (
    Employee.id,
    Employee.user_id,
    Employee.company_id,
    Employee.employee_id,
    Employee.first_name,
    Employee.last_name,
    Employee.company_email,
    Employee.department,
    Employee.department_id,
    Employee.designation,
    Employee.team,
    Employee.reporting_manager_id,
    Employee.manager_id,
    Employee.branch,
    Employee.branch_id,
    Employee.work_location,
    Employee.state_code,
    Employee.work_mode,
    Employee.employment_type,
    Employee.employment_status,
    Employee.joining_date,
    Employee.probation_end_date,
    Employee.shift,
    Employee.shift_id,
    Employee.role,
    Employee.status,
    Employee.is_active,
    Employee.is_deleted,
)

HR_PRIVILEGED_ROLES = frozenset({"hr_admin", "company_admin", "admin", "hr_manager", "executive"})
DIRECTORY_LIMITED_ROLES = frozenset({"it_admin", "recruiter"})


def resolve_tz(ctx: AISecurityContextProtocol) -> ZoneInfo:
    """Resolve company ZoneInfo safely, defaulting to Asia/Kolkata then UTC."""
    tz_name = getattr(ctx, "company_timezone", None) or "Asia/Kolkata"
    try:
        return ZoneInfo(str(tz_name).strip())
    except (ZoneInfoNotFoundError, Exception):
        try:
            return ZoneInfo("Asia/Kolkata")
        except Exception:
            return ZoneInfo("UTC")


def now_as_of(ctx: AISecurityContextProtocol) -> str:
    """Return current ISO-8601 timestamp in the company's timezone."""
    tz = resolve_tz(ctx)
    return datetime.now(tz).isoformat(timespec="seconds")


def company_today(ctx: AISecurityContextProtocol) -> date:
    """Return today's date in the company's configured timezone."""
    tz = resolve_tz(ctx)
    return datetime.now(timezone.utc).astimezone(tz).date()


def to_company_local(dt: datetime, tz: ZoneInfo) -> datetime:
    """Convert an aware or naive-UTC datetime into the company timezone."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz)


def format_local_time(dt: Optional[datetime], tz: ZoneInfo) -> Optional[str]:
    """Format a datetime in company local HH:MM (24h) format."""
    if dt is None:
        return None
    return to_company_local(dt, tz).strftime("%H:%M")


def parse_uuid(value: Optional[str | uuid.UUID]) -> Optional[uuid.UUID]:
    """Safely parse UUID string without raising."""
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return uuid.UUID(raw)
    except (ValueError, TypeError):
        return None


def validate_params(params: Any, schema_cls: type[TModel]) -> TModel:
    """Normalize None / dict / BaseModel parameters against strict tool schema."""
    if params is None:
        return schema_cls()
    if isinstance(params, schema_cls):
        return params
    if isinstance(params, BaseModel):
        return schema_cls.model_validate(params.model_dump())
    return schema_cls.model_validate(params)


def build_pagination(page: int, limit: int, total: int) -> PaginationMeta:
    """Build deterministic PaginationMeta."""
    total_pages = max(1, math.ceil(total / limit)) if limit > 0 else 1
    return PaginationMeta(
        page=page,
        limit=limit,
        total=total,
        total_pages=total_pages,
        has_more=(page * limit) < total,
    )


def denied_output(
    ctx: AISecurityContextProtocol,
    module: str,
    tool_name: str,
    summary: str,
    *,
    data: Optional[dict[str, Any]] = None,
    warnings: Optional[list[str]] = None,
) -> ToolExecutionOutput:
    """Construct a standardized access-denied ToolExecutionOutput."""
    return ToolExecutionOutput(
        status="denied",
        module=module,
        tool_name=tool_name,
        as_of=now_as_of(ctx),
        summary=summary,
        data=data or {},
        warnings=warnings or [],
        result_count=0,
    )


def empty_output(
    ctx: AISecurityContextProtocol,
    module: str,
    tool_name: str,
    summary: str,
    *,
    data: Optional[dict[str, Any]] = None,
    warnings: Optional[list[str]] = None,
    pagination: Optional[PaginationMeta] = None,
    tables: Optional[list[ToolTable]] = None,
    charts: Optional[list[ToolChart]] = None,
) -> ToolExecutionOutput:
    """Construct a standardized empty-result ToolExecutionOutput."""
    return ToolExecutionOutput(
        status="empty",
        module=module,
        tool_name=tool_name,
        as_of=now_as_of(ctx),
        summary=summary,
        data=data or {},
        tables=tables or [],
        charts=charts or [],
        pagination=pagination,
        warnings=warnings or [],
        result_count=0,
    )


def ok_output(
    ctx: AISecurityContextProtocol,
    module: str,
    tool_name: str,
    summary: str,
    *,
    status: str = "ok",
    data: Optional[dict[str, Any]] = None,
    tables: Optional[list[ToolTable]] = None,
    charts: Optional[list[ToolChart]] = None,
    citations: Optional[list[ToolCitation]] = None,
    pagination: Optional[PaginationMeta] = None,
    warnings: Optional[list[str]] = None,
    disambiguation_options: Optional[list[dict[str, Any]]] = None,
    result_count: int = 0,
) -> ToolExecutionOutput:
    """Construct a standardized success/partial/ambiguous ToolExecutionOutput."""
    return ToolExecutionOutput(
        status=status,  # type: ignore[arg-type]
        module=module,
        tool_name=tool_name,
        as_of=now_as_of(ctx),
        summary=summary,
        data=data or {},
        tables=tables or [],
        charts=charts or [],
        citations=citations or [],
        pagination=pagination,
        warnings=warnings or [],
        disambiguation_options=disambiguation_options or [],
        result_count=result_count,
    )


def is_hr_or_exec(ctx: AISecurityContextProtocol) -> bool:
    """Return True for HR Admin / Company Admin / Executive roles."""
    role = (ctx.operational_role or "").strip().lower()
    return role in HR_PRIVILEGED_ROLES


def is_limited_directory_role(ctx: AISecurityContextProtocol) -> bool:
    """Return True when caller is IT Admin / Recruiter without HR/Exec privileges."""
    role = (ctx.operational_role or "").strip().lower()
    return role in DIRECTORY_LIMITED_ROLES and not is_hr_or_exec(ctx)


def resolve_directory_scope(
    ctx: AISecurityContextProtocol,
) -> tuple[str, Optional[frozenset[uuid.UUID]]]:
    """Resolve employee visibility scope for directory tools ('none' | 'self' | 'team' | 'org')."""
    if ctx.is_super_admin or not ctx.company_id:
        return "none", None

    role = (ctx.operational_role or "").strip().lower()
    if ctx.can_access_org_directory() or role in HR_PRIVILEGED_ROLES or role in DIRECTORY_LIMITED_ROLES:
        return "org", None

    raw_scope = ctx.visible_employee_scope()
    if isinstance(raw_scope, str):
        norm = raw_scope.strip().lower()
        if norm == "org":
            return "org", None
        if norm == "team":
            ids = frozenset(ctx.team_employee_ids) if ctx.team_employee_ids is not None else (
                frozenset({ctx.employee_id}) if ctx.employee_id else frozenset()
            )
            return "team", ids
        if norm == "self":
            return "self", frozenset({ctx.employee_id}) if ctx.employee_id else frozenset()
        if norm == "none":
            return "none", None
    elif isinstance(raw_scope, (set, frozenset, list, tuple)):
        ids = frozenset(raw_scope)
        if role in ("employee", "intern") and not ctx.team_employee_ids:
            return "self", frozenset({ctx.employee_id}) if ctx.employee_id else ids
        return "team", ids

    if role == "manager":
        ids = frozenset(ctx.team_employee_ids) if ctx.team_employee_ids is not None else (
            frozenset({ctx.employee_id}) if ctx.employee_id else frozenset()
        )
        return "team", ids
    if ctx.employee_id:
        return "self", frozenset({ctx.employee_id})
    return "none", None


def resolve_hr_scope(
    ctx: AISecurityContextProtocol,
) -> tuple[str, Optional[frozenset[uuid.UUID]]]:
    """Resolve employee scope for HR operational modules (attendance, leave, performance, exits)."""
    if ctx.is_super_admin or not ctx.company_id:
        return "none", None

    role = (ctx.operational_role or "").strip().lower()
    if is_hr_or_exec(ctx):
        return "org", None

    if role == "manager":
        ids = frozenset(ctx.team_employee_ids) if ctx.team_employee_ids is not None else (
            frozenset({ctx.employee_id}) if ctx.employee_id else frozenset()
        )
        return "team", ids

    if ctx.employee_id:
        return "self", frozenset({ctx.employee_id})
    return "none", None


def emp_full_name(emp: Any) -> str:
    """Format full name from Employee-like object."""
    first = getattr(emp, "first_name", "") or ""
    last = getattr(emp, "last_name", "") or ""
    name = f"{first} {last}".strip()
    return name or getattr(emp, "employee_id", None) or "Employee"


def mask_last4(value: Optional[str]) -> Optional[str]:
    """Mask bank/account strings to at most last 4 characters."""
    if not value:
        return None
    cleaned = str(value).strip()
    if len(cleaned) <= 4:
        return "XXXX"
    return f"XXXX-{cleaned[-4:]}"


def build_employee_search_predicate(query_text: str, *, include_work_email: bool = True):
    """Build SQLite + PostgreSQL compatible search filter for Employee records."""
    cleaned = (query_text or "").strip()
    pattern = f"%{cleaned}%"
    clauses: list[Any] = [
        Employee.first_name.ilike(pattern),
        Employee.last_name.ilike(pattern),
        Employee.employee_id.ilike(pattern),
        Employee.department.ilike(pattern),
        Employee.designation.ilike(pattern),
    ]
    if include_work_email:
        clauses.append(Employee.company_email.ilike(pattern))

    parts = [p for p in cleaned.split() if p]
    if len(parts) >= 2:
        clauses.append(
            and_(
                Employee.first_name.ilike(f"%{parts[0]}%"),
                Employee.last_name.ilike(f"%{parts[-1]}%"),
            )
        )
    return or_(*clauses)


def build_name_only_predicate(name_text: str):
    """Build SQLite + PostgreSQL compatible name-matching predicate for Employee."""
    cleaned = (name_text or "").strip()
    pattern = f"%{cleaned}%"
    clauses: list[Any] = [
        Employee.first_name.ilike(pattern),
        Employee.last_name.ilike(pattern),
    ]
    parts = [p for p in cleaned.split() if p]
    if len(parts) >= 2:
        clauses.append(
            and_(
                Employee.first_name.ilike(f"%{parts[0]}%"),
                Employee.last_name.ilike(f"%{parts[-1]}%"),
            )
        )
    return or_(*clauses)


async def resolve_target_employee(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    *,
    module: str,
    tool_name: str,
    employee_id: Optional[str] = None,
    employee_name: Optional[str] = None,
    mine: bool = False,
    scope_mode: str = "hr",
) -> tuple[Optional[Employee], Optional[ToolExecutionOutput]]:
    """Resolve one target Employee with tenant isolation, scope enforcement, and ambiguity checks."""
    if ctx.is_super_admin or not ctx.company_id:
        return None, denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    scope, visible_ids = (
        resolve_directory_scope(ctx) if scope_mode == "directory" else resolve_hr_scope(ctx)
    )
    if scope == "none":
        return None, denied_output(ctx, module, tool_name, "Access denied for your role.")

    # Default to self when no explicit target is supplied
    if mine or (not employee_id and not employee_name):
        if not ctx.employee_id:
            return None, empty_output(
                ctx, module, tool_name, "No employee profile is linked to your account."
            )
        stmt = (
            select(Employee)
            .options(load_only(*SAFE_EMPLOYEE_COLUMNS))
            .where(
                Employee.id == ctx.employee_id,
                Employee.company_id == ctx.company_id,
                Employee.is_deleted == False,  # noqa: E712
            )
            .limit(1)
        )
        emp = (await session.execute(stmt)).scalar_one_or_none()
        if not emp:
            return None, empty_output(ctx, module, tool_name, "Your employee profile was not found.")
        return emp, None

    # Lookup by UUID or employee_code
    if employee_id:
        raw_id = employee_id.strip()
        if raw_id.lower() in {"self", "me", "mine"}:
            return await resolve_target_employee(
                session, ctx, module=module, tool_name=tool_name, mine=True, scope_mode=scope_mode
            )

        parsed_uuid = parse_uuid(raw_id)
        stmt = select(Employee).options(load_only(*SAFE_EMPLOYEE_COLUMNS)).where(
            Employee.company_id == ctx.company_id,
            Employee.is_deleted == False,  # noqa: E712
        )
        if parsed_uuid is not None:
            stmt = stmt.where(Employee.id == parsed_uuid)
        else:
            stmt = stmt.where(func_upper_eq(Employee.employee_id, raw_id))

        emp = (await session.execute(stmt.limit(1))).scalar_one_or_none()
        if not emp:
            return None, empty_output(
                ctx, module, tool_name, f"No employee found matching identifier '{raw_id}'."
            )
        if scope == "self" and emp.id != ctx.employee_id:
            return None, denied_output(
                ctx,
                module,
                tool_name,
                "Access denied: You can only view your own records.",
            )
        if scope == "team" and emp.id not in (visible_ids or frozenset()):
            return None, denied_output(
                ctx,
                module,
                tool_name,
                "Access denied: This employee is outside your reporting team.",
            )
        return emp, None

    # Lookup by employee_name
    cleaned_name = (employee_name or "").strip()
    if scope == "self":
        # Allow if searching own name
        own_name = (ctx.employee_name or "").strip().lower()
        if not ctx.employee_id or (own_name and cleaned_name.lower() not in own_name):
            return None, denied_output(
                ctx,
                module,
                tool_name,
                "Access denied: You can only view your own records.",
            )
        return await resolve_target_employee(
            session, ctx, module=module, tool_name=tool_name, mine=True, scope_mode=scope_mode
        )

    stmt = (
        select(Employee)
        .options(load_only(*SAFE_EMPLOYEE_COLUMNS))
        .where(
            Employee.company_id == ctx.company_id,
            Employee.is_deleted == False,  # noqa: E712
            build_name_only_predicate(cleaned_name),
        )
        .order_by(Employee.first_name.asc(), Employee.last_name.asc())
        .limit(15)
    )
    if scope == "team":
        team_list = list(visible_ids or frozenset())
        if not team_list:
            return None, empty_output(ctx, module, tool_name, "No employees found in your team.")
        stmt = stmt.where(Employee.id.in_(team_list))

    matches = list((await session.execute(stmt)).scalars().all())
    if not matches:
        return None, empty_output(
            ctx, module, tool_name, f"No visible employee found matching name '{cleaned_name}'."
        )
    if len(matches) > 1:
        # Check if exact full-name match narrows down to 1 person
        exact = [
            m for m in matches if emp_full_name(m).strip().lower() == cleaned_name.lower()
        ]
        if len(exact) == 1:
            return exact[0], None
        options = [
            {
                "id": str(m.id),
                "employee_id": m.employee_id,
                "name": emp_full_name(m),
                "department": m.department,
                "designation": m.designation,
            }
            for m in matches[:10]
        ]
        return None, ok_output(
            ctx,
            module,
            tool_name,
            f"Multiple employees match '{cleaned_name}'. Please specify the employee ID or department.",
            status="ambiguous",
            disambiguation_options=options,
            result_count=len(matches),
        )
    return matches[0], None


def func_upper_eq(col: Any, val: str):
    """Case-insensitive equality expression."""
    from sqlalchemy import func

    return func.upper(func.trim(col)) == val.strip().upper()


def extract_policy_snippet(text: str, terms: Sequence[str], max_len: int = 320) -> str:
    """Extract a concise readable snippet from policy text around matching keywords."""
    clean = " ".join((text or "").split())
    if not clean:
        return ""
    if len(clean) <= max_len:
        return clean
    lower = clean.lower()
    hit_idx = -1
    for t in terms:
        pos = lower.find(t.lower())
        if pos != -1:
            hit_idx = pos
            break
    if hit_idx == -1:
        return clean[: max_len - 3].rstrip() + "..."
    start = max(0, hit_idx - 80)
    end = min(len(clean), start + max_len)
    snippet = clean[start:end].strip()
    if start > 0:
        snippet = "..." + snippet
    if end < len(clean):
        snippet = snippet.rstrip() + "..."
    return snippet


# Submodule exports placed at bottom to prevent circular imports
from app.services.ai_assistant.tools.operations import (  # noqa: E402
    analytics_workforce_summary,
    assets_list_assigned,
    assets_list_pending_returns,
    documents_list_expiring,
    documents_list_pending,
    notice_period_list_active,
    offboarding_list_pending,
    organization_get_settings,
    performance_list_pending_reviews,
    platform_get_summary,
    resignation_list_active,
    support_list_tickets,
    termination_list_in_progress,
)
from app.services.ai_assistant.tools.time_and_pay import (  # noqa: E402
    attendance_daily_summary,
    attendance_employee_history,
    attendance_list_absent,
    attendance_list_late,
    evaluate_daily_attendance,
    leave_get_balance,
    leave_list_current,
    leave_list_pending,
    payroll_get_own_payslips,
    payroll_get_run_status,
    payroll_list_pending_payments,
)
from app.services.ai_assistant.tools.workforce import (  # noqa: E402
    departments_distribution,
    departments_list,
    designations_list,
    employees_count,
    employees_get_profile,
    employees_list,
    employees_search,
    onboarding_joining_summary,
    onboarding_list_pending,
    recruitment_list_jobs,
    recruitment_pipeline_summary,
)

ALL_TOOLS: dict[str, Any] = {
    "employees.list": employees_list,
    "employees.search": employees_search,
    "employees.get_profile": employees_get_profile,
    "employees.count": employees_count,
    "departments.list": departments_list,
    "departments.distribution": departments_distribution,
    "designations.list": designations_list,
    "recruitment.list_jobs": recruitment_list_jobs,
    "recruitment.pipeline_summary": recruitment_pipeline_summary,
    "onboarding.list_pending": onboarding_list_pending,
    "onboarding.joining_summary": onboarding_joining_summary,
    "attendance.daily_summary": attendance_daily_summary,
    "attendance.list_absent": attendance_list_absent,
    "attendance.list_late": attendance_list_late,
    "attendance.employee_history": attendance_employee_history,
    "leave.list_pending": leave_list_pending,
    "leave.list_current": leave_list_current,
    "leave.get_balance": leave_get_balance,
    "payroll.get_run_status": payroll_get_run_status,
    "payroll.list_pending_payments": payroll_list_pending_payments,
    "payroll.get_own_payslips": payroll_get_own_payslips,
    "performance.list_pending_reviews": performance_list_pending_reviews,
    "assets.list_assigned": assets_list_assigned,
    "assets.list_pending_returns": assets_list_pending_returns,
    "documents.list_pending": documents_list_pending,
    "documents.list_expiring": documents_list_expiring,
    "resignation.list_active": resignation_list_active,
    "notice_period.list_active": notice_period_list_active,
    "termination.list_in_progress": termination_list_in_progress,
    "offboarding.list_pending": offboarding_list_pending,
    "support.list_tickets": support_list_tickets,
    "organization.get_settings": organization_get_settings,
    "analytics.workforce_summary": analytics_workforce_summary,
    "platform.get_summary": platform_get_summary,
}

__all__ = [
    "ALL_TOOLS",
    "analytics_workforce_summary",
    "assets_list_assigned",
    "assets_list_pending_returns",
    "attendance_daily_summary",
    "attendance_employee_history",
    "attendance_list_absent",
    "attendance_list_late",
    "departments_distribution",
    "departments_list",
    "designations_list",
    "documents_list_expiring",
    "documents_list_pending",
    "employees_count",
    "employees_get_profile",
    "employees_list",
    "employees_search",
    "evaluate_daily_attendance",
    "leave_get_balance",
    "leave_list_current",
    "leave_list_pending",
    "notice_period_list_active",
    "offboarding_list_pending",
    "onboarding_joining_summary",
    "onboarding_list_pending",
    "organization_get_settings",
    "payroll_get_own_payslips",
    "payroll_get_run_status",
    "payroll_list_pending_payments",
    "performance_list_pending_reviews",
    "platform_get_summary",
    "recruitment_list_jobs",
    "recruitment_pipeline_summary",
    "resignation_list_active",
    "support_list_tickets",
    "termination_list_in_progress",
]

