"""Read-only AI Assistant tools for Workforce, Departments, Recruitment & Onboarding (Modules 1-4)."""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date
from typing import Any, Optional

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from app.models.department import Department
from app.models.employee import Employee
from app.models.employee_onboarding import EmployeeOnboarding, OnboardingTaskChecklist
from app.models.onboarding import Designation
from app.models.recruitment import (
    Application,
    Interview,
    InterviewRound,
    InterviewSchedule,
    Job,
    JobRequisition,
    Offer,
)
from app.models.user import User
from app.services.ai_assistant.schemas import (
    AISecurityContextProtocol,
    DepartmentsDistributionInput,
    DepartmentsListInput,
    DesignationsListInput,
    EmployeeGetProfileInput,
    EmployeesCountInput,
    EmployeesListInput,
    EmployeesSearchInput,
    OnboardingJoiningSummaryInput,
    OnboardingListPendingInput,
    RecruitmentListJobsInput,
    RecruitmentPipelineSummaryInput,
    ToolChart,
    ToolExecutionOutput,
    ToolTable,
)
from app.services.ai_assistant.tools import (
    SAFE_EMPLOYEE_COLUMNS,
    build_employee_search_predicate,
    build_name_only_predicate,
    build_pagination,
    company_today,
    denied_output,
    emp_full_name,
    empty_output,
    is_hr_or_exec,
    is_limited_directory_role,
    ok_output,
    parse_uuid,
    resolve_directory_scope,
    resolve_target_employee,
    validate_params,
)


def _apply_employee_status_filter(stmt: Any, status_val: Optional[str]) -> Any:
    """Apply consistent status/employment_status filter on Employee queries."""
    if not status_val or status_val.strip().lower() in {"", "all"}:
        return stmt
    norm = status_val.strip().upper().replace(" ", "_")
    if norm == "INACTIVE":
        return stmt.where(
            or_(
                func.upper(Employee.status).in_(["INACTIVE", "DISABLED", "DEACTIVATED"]),
                func.upper(Employee.employment_status) == "INACTIVE",
            )
        )
    return stmt.where(
        or_(
            func.upper(Employee.status) == norm,
            func.upper(Employee.employment_status) == norm,
        )
    )


def _apply_scope_filter(
    filters: list[Any],
    scope: str,
    visible_ids: Optional[frozenset[uuid.UUID]],
) -> Optional[bool]:
    """Append employee visibility filter; return False if scope resolves to empty set."""
    if scope == "org":
        return True
    if scope in ("team", "self"):
        id_list = list(visible_ids or frozenset())
        if not id_list:
            return False
        filters.append(Employee.id.in_(id_list))
        return True
    return False


# ---------------------------------------------------------------------------
# 1. employees.list
# ---------------------------------------------------------------------------


async def employees_list(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[EmployeesListInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List employees in the caller's authorized scope with filters, sorting, and pagination."""
    module = "workforce"
    tool_name = "employees.list"
    p = validate_params(params, EmployeesListInput)

    scope, visible_ids = resolve_directory_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(
            ctx, module, tool_name, "Access denied: You are not authorized to view tenant employee records."
        )

    warnings: list[str] = []
    if scope == "self":
        if not ctx.employee_id:
            return denied_output(
                ctx, module, tool_name, "Access denied: Only managers, HR, or executives can list employees."
            )
        if p.department or p.manager_name or (
            p.search
            and p.search.strip().lower() not in (ctx.employee_name or "").lower()
            and p.search.strip().upper() != (ctx.employee_code or "").upper()
        ):
            return denied_output(
                ctx,
                module,
                tool_name,
                "Access denied: Employees can only view their own record and cannot query the company directory.",
            )
        warnings.append("Directory scope is restricted to your own employee record.")

    filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if not _apply_scope_filter(filters, scope, visible_ids):
        return empty_output(ctx, module, tool_name, "No employees found in your authorized scope.")

    if p.department and p.department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())
    if p.employment_type and p.employment_type.strip().lower() not in {"", "all"}:
        filters.append(func.upper(Employee.employment_type) == p.employment_type.strip().upper())
    if p.joined_from:
        filters.append(Employee.joining_date >= p.joined_from)
    if p.joined_to:
        filters.append(Employee.joining_date <= p.joined_to)
    if p.search:
        filters.append(build_employee_search_predicate(p.search, include_work_email=True))

    manager_alias = aliased(Employee)
    need_manager_join = bool(p.manager_name and p.manager_name.strip())

    count_stmt = select(func.count(Employee.id)).select_from(Employee)
    if need_manager_join:
        count_stmt = count_stmt.join(
            manager_alias,
            func.coalesce(Employee.reporting_manager_id, Employee.manager_id) == manager_alias.id,
        )
    count_stmt = count_stmt.where(and_(*filters))
    count_stmt = _apply_employee_status_filter(count_stmt, p.status)
    if need_manager_join and p.manager_name:
        m_pat = f"%{p.manager_name.strip()}%"
        m_clauses = [
            manager_alias.first_name.ilike(m_pat),
            manager_alias.last_name.ilike(m_pat),
            manager_alias.employee_id.ilike(m_pat),
        ]
        m_parts = [part for part in p.manager_name.strip().split() if part]
        if len(m_parts) >= 2:
            m_clauses.append(
                and_(
                    manager_alias.first_name.ilike(f"%{m_parts[0]}%"),
                    manager_alias.last_name.ilike(f"%{m_parts[-1]}%"),
                )
            )
        count_stmt = count_stmt.where(or_(*m_clauses))

    total = int((await session.execute(count_stmt)).scalar() or 0)
    pagination = build_pagination(p.page, p.limit, total)

    if total == 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            "No employees matched the specified filters.",
            pagination=pagination,
            warnings=warnings,
        )

    sort_map = {
        "joining_date": [Employee.joining_date],
        "department": [Employee.department, Employee.first_name],
        "employee_id": [Employee.employee_id],
        "status": [Employee.status, Employee.first_name],
        "name": [Employee.first_name, Employee.last_name],
    }
    sort_cols = sort_map.get(p.sort_by, [Employee.first_name, Employee.last_name])
    order_exprs = [c.desc() if p.sort_order == "desc" else c.asc() for c in sort_cols]
    order_exprs.append(Employee.id.asc())

    offset = (p.page - 1) * p.limit
    list_stmt = (
        select(Employee, manager_alias.first_name, manager_alias.last_name)
        .options(load_only(*SAFE_EMPLOYEE_COLUMNS))
        .outerjoin(
            manager_alias,
            func.coalesce(Employee.reporting_manager_id, Employee.manager_id) == manager_alias.id,
        )
        .where(and_(*filters))
    )
    list_stmt = _apply_employee_status_filter(list_stmt, p.status)
    if need_manager_join and p.manager_name:
        m_pat = f"%{p.manager_name.strip()}%"
        m_clauses = [
            manager_alias.first_name.ilike(m_pat),
            manager_alias.last_name.ilike(m_pat),
            manager_alias.employee_id.ilike(m_pat),
        ]
        m_parts = [part for part in p.manager_name.strip().split() if part]
        if len(m_parts) >= 2:
            m_clauses.append(
                and_(
                    manager_alias.first_name.ilike(f"%{m_parts[0]}%"),
                    manager_alias.last_name.ilike(f"%{m_parts[-1]}%"),
                )
            )
        list_stmt = list_stmt.where(or_(*m_clauses))

    list_stmt = list_stmt.order_by(*order_exprs).limit(p.limit).offset(offset)
    rows = (await session.execute(list_stmt)).all()

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    limited = is_limited_directory_role(ctx)
    for emp, mgr_first, mgr_last in rows:
        full_name = emp_full_name(emp)
        mgr_name = f"{mgr_first or ''} {mgr_last or ''}".strip() or None
        status_label = emp.employment_status or emp.status
        joined_str = emp.joining_date.isoformat() if emp.joining_date else None
        item: dict[str, Any] = {
            "id": str(emp.id),
            "employee_id": emp.employee_id,
            "name": full_name,
            "department": emp.department,
            "designation": emp.designation,
            "status": emp.status,
            "employment_status": emp.employment_status,
            "employment_type": emp.employment_type,
            "joining_date": joined_str,
            "manager_name": mgr_name,
            "work_location": emp.work_location,
        }
        if not limited:
            item["company_email"] = emp.company_email
            item["work_mode"] = emp.work_mode
        items.append(item)
        table_rows.append([
            emp.employee_id,
            full_name,
            emp.department,
            emp.designation,
            status_label,
            emp.employment_type,
            joined_str or "N/A",
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} employee(s) matching your criteria (showing {len(items)} on page {p.page}).",
        data={"employees": items, "scope": scope, "total": total},
        tables=[
            ToolTable(
                title="Employees Directory",
                headers=[
                    "Employee ID",
                    "Employee Name",
                    "Department",
                    "Designation",
                    "Status",
                    "Employment Type",
                    "Joining Date",
                ],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        warnings=warnings,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 2. employees.search
# ---------------------------------------------------------------------------


async def employees_search(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: EmployeesSearchInput | dict[str, Any],
) -> ToolExecutionOutput:
    """Search employees by name, employee code, work email, department, or designation."""
    module = "workforce"
    tool_name = "employees.search"
    p = validate_params(params, EmployeesSearchInput)

    scope, visible_ids = resolve_directory_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    if scope == "self":
        if not ctx.employee_id:
            return denied_output(ctx, module, tool_name, "Access denied: Cannot search directory.")
        q_low = p.query.strip().lower()
        own_name = (ctx.employee_name or "").lower()
        own_code = (ctx.employee_code or "").lower()
        if q_low not in own_name and q_low != own_code:
            return denied_output(
                ctx, module, tool_name, "Access denied: Employees can only search their own record."
            )

    filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
        build_employee_search_predicate(p.query),
    ]
    if not _apply_scope_filter(filters, scope, visible_ids):
        return empty_output(ctx, module, tool_name, "No employees found in your authorized scope.")

    total = int((await session.execute(select(func.count(Employee.id)).where(and_(*filters)))).scalar() or 0)
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            f"No employees found matching '{p.query}'.",
            pagination=pagination,
        )

    offset = (p.page - 1) * p.limit
    stmt = (
        select(Employee)
        .options(load_only(*SAFE_EMPLOYEE_COLUMNS))
        .where(and_(*filters))
        .order_by(Employee.first_name.asc(), Employee.last_name.asc(), Employee.id.asc())
        .limit(p.limit)
        .offset(offset)
    )
    employees = list((await session.execute(stmt)).scalars().all())

    q_clean = p.query.strip().lower()
    name_matches = [
        emp
        for emp in employees
        if q_clean in (emp.first_name or "").lower()
        or q_clean in (emp.last_name or "").lower()
        or q_clean in emp_full_name(emp).lower()
    ]
    is_exact_code_match = any((emp.employee_id or "").strip().lower() == q_clean for emp in employees)

    limited = is_limited_directory_role(ctx)
    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for emp in employees:
        full_name = emp_full_name(emp)
        item: dict[str, Any] = {
            "id": str(emp.id),
            "employee_id": emp.employee_id,
            "name": full_name,
            "department": emp.department,
            "designation": emp.designation,
            "status": emp.status,
            "employment_status": emp.employment_status,
            "employment_type": emp.employment_type,
        }
        if not limited:
            item["company_email"] = emp.company_email
        items.append(item)
        table_rows.append([
            emp.employee_id,
            full_name,
            emp.department,
            emp.designation,
            emp.employment_status or emp.status,
            emp.employment_type,
            emp.joining_date.isoformat() if emp.joining_date else "N/A",
        ])

    should_disambiguate = (
        total > 1
        and not is_exact_code_match
        and (p.disambiguate or len(name_matches) > 1)
    )
    disambig_options: list[dict[str, Any]] = []
    status_val = "ok"
    summary = f"Found {total} employee(s) matching '{p.query}'."
    if should_disambiguate:
        status_val = "ambiguous"
        disambig_options = [
            {
                "id": item["id"],
                "employee_id": item["employee_id"],
                "name": item["name"],
                "department": item["department"],
                "designation": item["designation"],
            }
            for item in items[:10]
        ]
        summary = (
            f"Multiple employees ({total}) matched '{p.query}'. Please clarify by employee ID or department."
        )

    return ok_output(
        ctx,
        module,
        tool_name,
        summary,
        status=status_val,
        data={"employees": items, "query": p.query, "total": total},
        tables=[
            ToolTable(
                title=f"Search Results for '{p.query}'",
                headers=[
                    "Employee ID",
                    "Employee Name",
                    "Department",
                    "Designation",
                    "Status",
                    "Employment Type",
                    "Joining Date",
                ],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        disambiguation_options=disambig_options,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 3. employees.get_profile
# ---------------------------------------------------------------------------


async def employees_get_profile(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[EmployeeGetProfileInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Retrieve a single employee's safe profile enforcing strict visibility and PII redaction."""
    module = "workforce"
    tool_name = "employees.get_profile"
    p = validate_params(params, EmployeeGetProfileInput)

    emp, err_out = await resolve_target_employee(
        session,
        ctx,
        module=module,
        tool_name=tool_name,
        employee_id=p.employee_id,
        employee_name=p.name,
        mine=p.mine,
        scope_mode="directory",
    )
    if err_out is not None or emp is None:
        return err_out or empty_output(ctx, module, tool_name, "Employee profile not found.")

    is_self = ctx.employee_id is not None and emp.id == ctx.employee_id
    can_view_contact = is_self or is_hr_or_exec(ctx) or (
        (ctx.operational_role or "").strip().lower() == "manager"
        and emp.id in (ctx.team_employee_ids or frozenset())
    )
    can_view_salary = is_self or ctx.can_access_individual_salaries()

    # Load manager name and optional permitted fields in a single targeted query
    mgr_name: Optional[str] = None
    mgr_id = emp.reporting_manager_id or emp.manager_id
    if mgr_id:
        mgr_row = (
            await session.execute(
                select(Employee.first_name, Employee.last_name, Employee.employee_id).where(
                    Employee.id == mgr_id,
                    Employee.company_id == ctx.company_id,
                )
            )
        ).one_or_none()
        if mgr_row:
            mgr_name = f"{mgr_row[0] or ''} {mgr_row[1] or ''}".strip() or mgr_row[2]

    extra_cols: list[Any] = []
    if can_view_contact:
        extra_cols.extend([Employee.phone, Employee.personal_email])
    if can_view_salary:
        extra_cols.extend([Employee.ctc, Employee.basic_salary, Employee.hra, Employee.bonus])

    extra_data: dict[str, Any] = {}
    if extra_cols:
        extra_row = (
            await session.execute(select(*extra_cols).where(Employee.id == emp.id))
        ).mappings().one_or_none()
        if extra_row:
            extra_data = dict(extra_row)

    full_name = emp_full_name(emp)
    profile: dict[str, Any] = {
        "id": str(emp.id),
        "employee_id": emp.employee_id,
        "name": full_name,
        "first_name": emp.first_name,
        "last_name": emp.last_name,
        "company_email": emp.company_email,
        "department": emp.department,
        "designation": emp.designation,
        "team": emp.team,
        "manager_name": mgr_name,
        "work_location": emp.work_location,
        "branch": emp.branch,
        "work_mode": emp.work_mode,
        "employment_type": emp.employment_type,
        "employment_status": emp.employment_status,
        "status": emp.status,
        "joining_date": emp.joining_date.isoformat() if emp.joining_date else None,
        "probation_end_date": emp.probation_end_date.isoformat() if emp.probation_end_date else None,
        "shift": emp.shift,
        "is_active": emp.is_active,
    }
    if can_view_contact:
        profile["phone"] = extra_data.get("phone")
        profile["personal_email"] = extra_data.get("personal_email")
    if can_view_salary:
        profile["compensation"] = {
            "ctc": float(extra_data["ctc"]) if extra_data.get("ctc") is not None else None,
            "basic_salary": (
                float(extra_data["basic_salary"]) if extra_data.get("basic_salary") is not None else None
            ),
            "hra": float(extra_data["hra"]) if extra_data.get("hra") is not None else None,
            "bonus": float(extra_data["bonus"]) if extra_data.get("bonus") is not None else None,
        }

    table_rows = [
        ["Employee ID", emp.employee_id],
        ["Name", full_name],
        ["Department", emp.department],
        ["Designation", emp.designation],
        ["Manager", mgr_name or "N/A"],
        ["Work Email", emp.company_email or "N/A"],
        ["Employment Type", emp.employment_type],
        ["Status", emp.employment_status or emp.status],
        ["Joining Date", profile["joining_date"] or "N/A"],
        ["Work Location", emp.work_location or emp.branch or "N/A"],
    ]

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Profile for {full_name} ({emp.employee_id}) — {emp.designation}, {emp.department}.",
        data={"profile": profile},
        tables=[ToolTable(title=f"Employee Profile: {full_name}", headers=["Field", "Value"], rows=table_rows)],
        result_count=1,
    )


# ---------------------------------------------------------------------------
# 4. employees.count
# ---------------------------------------------------------------------------


async def employees_count(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[EmployeesCountInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Return exact SQL employee headcount and breakdowns by status and employment type."""
    module = "workforce"
    tool_name = "employees.count"
    p = validate_params(params, EmployeesCountInput)

    scope, visible_ids = resolve_directory_scope(ctx)
    if scope in ("none", "self") or not ctx.company_id:
        return denied_output(
            ctx, module, tool_name, "Access denied: Workforce count metrics require manager or admin access."
        )

    filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if not _apply_scope_filter(filters, scope, visible_ids):
        return empty_output(ctx, module, tool_name, "No employees found in your scope.")

    if p.department and p.department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())
    if p.employment_type and p.employment_type.strip().lower() not in {"", "all"}:
        filters.append(func.upper(Employee.employment_type) == p.employment_type.strip().upper())

    base_stmt = select(func.count(Employee.id)).where(and_(*filters))
    base_stmt = _apply_employee_status_filter(base_stmt, p.status)
    total_count = int((await session.execute(base_stmt)).scalar() or 0)

    active_filters = list(filters) + [
        func.upper(Employee.status) == "ACTIVE",
        func.upper(Employee.employment_status).notin_(["EXITED", "TERMINATED"]),
    ]
    active_count = int((await session.execute(select(func.count(Employee.id)).where(and_(*active_filters)))).scalar() or 0)

    status_rows = (
        await session.execute(
            select(Employee.employment_status, func.count(Employee.id))
            .where(and_(*filters))
            .group_by(Employee.employment_status)
        )
    ).all()
    by_employment_status = {str(st or "UNKNOWN"): int(cnt or 0) for st, cnt in status_rows}

    type_rows = (
        await session.execute(
            select(Employee.employment_type, func.count(Employee.id))
            .where(and_(*filters))
            .group_by(Employee.employment_type)
        )
    ).all()
    by_employment_type = {str(et or "UNKNOWN"): int(cnt or 0) for et, cnt in type_rows}

    today = company_today(ctx)
    period_start = p.joined_from or today.replace(day=1)
    period_end = p.joined_to or today
    joined_in_period = int(
        (
            await session.execute(
                select(func.count(Employee.id)).where(
                    and_(
                        *filters,
                        Employee.joining_date >= period_start,
                        Employee.joining_date <= period_end,
                    )
                )
            )
        ).scalar()
        or 0
    )

    table_rows = [
        ["Total Employees", total_count],
        ["Active Employees", active_count],
        [f"Joined ({period_start.isoformat()} to {period_end.isoformat()})", joined_in_period],
    ]
    for st, cnt in sorted(by_employment_status.items()):
        table_rows.append([f"Status: {st}", cnt])
    for et, cnt in sorted(by_employment_type.items()):
        table_rows.append([f"Type: {et}", cnt])

    chart_data = [{"category": st, "count": cnt} for st, cnt in sorted(by_employment_status.items())]

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Headcount summary ({scope} scope): {total_count} total employee(s), {active_count} active.",
        data={
            "scope": scope,
            "total": total_count,
            "active": active_count,
            "joined_in_period": joined_in_period,
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "by_employment_status": by_employment_status,
            "by_employment_type": by_employment_type,
        },
        tables=[ToolTable(title="Workforce Headcount Breakdown", headers=["Metric", "Count"], rows=table_rows)],
        charts=[ToolChart(title="Headcount by Employment Status", chart_type="bar", data=chart_data)],
        result_count=total_count,
    )


# ---------------------------------------------------------------------------
# 5. departments.list
# ---------------------------------------------------------------------------


async def departments_list(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[DepartmentsListInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List company departments with batched employee counts and manager names (zero N+1)."""
    module = "workforce"
    tool_name = "departments.list"
    p = validate_params(params, DepartmentsListInput)

    if ctx.is_super_admin or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    filters: list[Any] = [
        Department.company_id == ctx.company_id,
        Department.is_deleted == False,  # noqa: E712
    ]
    if p.status and p.status.strip().lower() not in {"", "all"}:
        filters.append(func.upper(Department.status) == p.status.strip().upper())
    if p.search and p.search.strip():
        pat = f"%{p.search.strip()}%"
        filters.append(or_(Department.department_name.ilike(pat), Department.department_code.ilike(pat)))

    total = int((await session.execute(select(func.count(Department.id)).where(and_(*filters)))).scalar() or 0)
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No departments found.", pagination=pagination)

    offset = (p.page - 1) * p.limit
    dept_stmt = (
        select(Department, User.name.label("manager_name"))
        .outerjoin(User, Department.manager_id == User.id)
        .where(and_(*filters))
        .order_by(Department.department_name.asc(), Department.id.asc())
        .limit(p.limit)
        .offset(offset)
    )
    dept_rows = (await session.execute(dept_stmt)).all()

    # Batch employee count by department_id and normalized department name (zero N+1)
    emp_counts_rows = (
        await session.execute(
            select(
                Employee.department_id,
                func.lower(func.trim(Employee.department)),
                func.count(Employee.id),
            )
            .where(
                Employee.company_id == ctx.company_id,
                Employee.is_deleted == False,  # noqa: E712
            )
            .group_by(Employee.department_id, func.lower(func.trim(Employee.department)))
        )
    ).all()

    count_by_id: dict[uuid.UUID, int] = defaultdict(int)
    count_by_name: dict[str, int] = defaultdict(int)
    for d_id, d_name, cnt in emp_counts_rows:
        c = int(cnt or 0)
        if d_id is not None:
            count_by_id[d_id] += c
        elif d_name:
            count_by_name[str(d_name).strip().lower()] += c

    desig_by_dept: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if p.include_designations:
        desig_rows = (
            await session.execute(
                select(
                    func.lower(func.trim(Employee.department)),
                    Employee.designation,
                    func.count(Employee.id),
                )
                .where(
                    Employee.company_id == ctx.company_id,
                    Employee.is_deleted == False,  # noqa: E712
                )
                .group_by(func.lower(func.trim(Employee.department)), Employee.designation)
            )
        ).all()
        for d_name, desig, cnt in desig_rows:
            if d_name and desig:
                desig_by_dept[str(d_name)].append({"designation": desig, "count": int(cnt or 0)})

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for dept, mgr_name in dept_rows:
        emp_count = count_by_id.get(dept.id, 0) + count_by_name.get(dept.department_name.strip().lower(), 0)
        item: dict[str, Any] = {
            "id": str(dept.id),
            "code": dept.department_code,
            "name": dept.department_name,
            "location": dept.location,
            "status": dept.status,
            "manager_name": mgr_name,
            "employee_count": emp_count,
            "capacity": dept.employee_capacity,
        }
        if p.include_designations:
            item["designations"] = desig_by_dept.get(dept.department_name.strip().lower(), [])
        items.append(item)
        table_rows.append([
            dept.department_code,
            dept.department_name,
            mgr_name or "Unassigned",
            emp_count,
            dept.location,
            dept.status,
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} department(s) (showing {len(items)} on page {p.page}).",
        data={"departments": items, "total": total},
        tables=[
            ToolTable(
                title="Departments",
                headers=["Code", "Department", "Manager", "Employees", "Location", "Status"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 6. departments.distribution
# ---------------------------------------------------------------------------


async def departments_distribution(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[DepartmentsDistributionInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Return department headcount distribution and optional reporting hierarchy for a manager."""
    module = "workforce"
    tool_name = "departments.distribution"
    p = validate_params(params, DepartmentsDistributionInput)

    scope, visible_ids = resolve_directory_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    # Reporting hierarchy branch ("who reports to manager X")
    if p.manager_name or p.manager_id:
        if scope == "self":
            return denied_output(
                ctx, module, tool_name, "Access denied: Employees cannot query reporting hierarchies."
            )
        mgr_emp, err_out = await resolve_target_employee(
            session,
            ctx,
            module=module,
            tool_name=tool_name,
            employee_id=p.manager_id,
            employee_name=p.manager_name,
            scope_mode="directory",
        )
        if err_out is not None or mgr_emp is None:
            return err_out or empty_output(ctx, module, tool_name, "Manager not found.")

        if scope == "team" and mgr_emp.id not in (visible_ids or frozenset()) and mgr_emp.id != ctx.employee_id:
            return denied_output(
                ctx, module, tool_name, "Access denied: Manager is outside your visible reporting tree."
            )

        direct_stmt = (
            select(Employee)
            .options(load_only(*SAFE_EMPLOYEE_COLUMNS))
            .where(
                Employee.company_id == ctx.company_id,
                Employee.is_deleted == False,  # noqa: E712
                or_(
                    Employee.reporting_manager_id == mgr_emp.id,
                    Employee.manager_id == mgr_emp.id,
                ),
            )
            .order_by(Employee.first_name.asc(), Employee.last_name.asc())
        )
        if scope == "team":
            direct_stmt = direct_stmt.where(Employee.id.in_(list(visible_ids or frozenset())))
        reports = list((await session.execute(direct_stmt)).scalars().all())
        if not reports:
            return empty_output(
                ctx,
                module,
                tool_name,
                f"No direct reports found under {emp_full_name(mgr_emp)} ({mgr_emp.employee_id}).",
                data={"manager": {"id": str(mgr_emp.id), "employee_id": mgr_emp.employee_id, "name": emp_full_name(mgr_emp)}},
            )

        report_ids = [r.id for r in reports]
        indirect_counts: dict[uuid.UUID, int] = defaultdict(int)
        if p.include_reporting_tree and report_ids:
            sub_rows = (
                await session.execute(
                    select(
                        func.coalesce(Employee.reporting_manager_id, Employee.manager_id),
                        func.count(Employee.id),
                    )
                    .where(
                        Employee.company_id == ctx.company_id,
                        Employee.is_deleted == False,  # noqa: E712
                        or_(
                            Employee.reporting_manager_id.in_(report_ids),
                            Employee.manager_id.in_(report_ids),
                        ),
                    )
                    .group_by(func.coalesce(Employee.reporting_manager_id, Employee.manager_id))
                )
            ).all()
            for parent_id, cnt in sub_rows:
                if parent_id:
                    indirect_counts[parent_id] += int(cnt or 0)

        direct_items = []
        table_rows = []
        for rep in reports:
            r_name = emp_full_name(rep)
            sub_cnt = indirect_counts.get(rep.id, 0)
            direct_items.append({
                "id": str(rep.id),
                "employee_id": rep.employee_id,
                "name": r_name,
                "department": rep.department,
                "designation": rep.designation,
                "status": rep.employment_status or rep.status,
                "direct_reports_count": sub_cnt,
            })
            table_rows.append([
                rep.employee_id,
                r_name,
                rep.department,
                rep.designation,
                rep.employment_status or rep.status,
                sub_cnt,
            ])

        mgr_name = emp_full_name(mgr_emp)
        return ok_output(
            ctx,
            module,
            tool_name,
            f"{mgr_name} ({mgr_emp.employee_id}) has {len(reports)} direct report(s).",
            data={
                "manager": {
                    "id": str(mgr_emp.id),
                    "employee_id": mgr_emp.employee_id,
                    "name": mgr_name,
                    "department": mgr_emp.department,
                    "designation": mgr_emp.designation,
                },
                "direct_reports": direct_items,
            },
            tables=[
                ToolTable(
                    title=f"Direct Reports to {mgr_name}",
                    headers=["Employee ID", "Employee Name", "Department", "Designation", "Status", "Sub-Reports"],
                    rows=table_rows,
                    total=len(reports),
                )
            ],
            result_count=len(reports),
        )

    # Department distribution breakdown
    if scope == "self":
        return denied_output(
            ctx, module, tool_name, "Access denied: Department workforce distribution requires manager or admin access."
        )

    filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
        func.upper(Employee.status) == "ACTIVE",
    ]
    if not _apply_scope_filter(filters, scope, visible_ids):
        return empty_output(ctx, module, tool_name, "No employees found in your scope.")
    if p.department and p.department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    rows = (
        await session.execute(
            select(Employee.department, func.count(Employee.id))
            .where(and_(*filters))
            .group_by(Employee.department)
            .order_by(func.count(Employee.id).desc(), Employee.department.asc())
        )
    ).all()

    total_active = sum(int(cnt or 0) for _, cnt in rows)
    if total_active == 0:
        return empty_output(ctx, module, tool_name, "No active employees found for distribution analysis.")

    dist_items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    chart_data: list[dict[str, Any]] = []
    for dept_name, cnt in rows:
        c = int(cnt or 0)
        pct = round((c / total_active) * 100.0, 2)
        d_label = dept_name or "Unassigned"
        dist_items.append({"department": d_label, "count": c, "percentage": pct})
        table_rows.append([d_label, c, f"{pct:.2f}%"])
        chart_data.append({"department": d_label, "count": c, "percentage": pct})

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Active workforce distribution across {len(dist_items)} department(s) ({total_active} employees total).",
        data={"total_employees": total_active, "distribution": dist_items, "scope": scope},
        tables=[
            ToolTable(
                title="Department Headcount Distribution",
                headers=["Department", "Headcount", "Share (%)"],
                rows=table_rows,
                total=len(dist_items),
            )
        ],
        charts=[
            ToolChart(
                title="Department Distribution",
                chart_type="bar",
                data=chart_data,
            )
        ],
        result_count=len(dist_items),
    )


# ---------------------------------------------------------------------------
# 7. designations.list
# ---------------------------------------------------------------------------


async def designations_list(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[DesignationsListInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List company designations merged with active employee counts via single batch GROUP BY."""
    module = "workforce"
    tool_name = "designations.list"
    p = validate_params(params, DesignationsListInput)

    if ctx.is_super_admin or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    desig_rows = (
        await session.execute(
            select(Designation).where(Designation.company_id == ctx.company_id).order_by(Designation.name.asc())
        )
    ).scalars().all()

    emp_filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if p.department and p.department.strip().lower() not in {"", "all"}:
        emp_filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    emp_counts_rows = (
        await session.execute(
            select(Employee.designation, func.count(Employee.id))
            .where(and_(*emp_filters))
            .group_by(Employee.designation)
        )
    ).all()

    merged: dict[str, dict[str, Any]] = {}
    if not p.department:
        for d in desig_rows:
            key = d.name.strip().lower()
            merged[key] = {
                "name": d.name,
                "description": d.description,
                "employee_count": 0,
            }

    for desig_name, cnt in emp_counts_rows:
        if not desig_name:
            continue
        key = desig_name.strip().lower()
        if key in merged:
            merged[key]["employee_count"] += int(cnt or 0)
        else:
            merged[key] = {
                "name": desig_name.strip(),
                "description": None,
                "employee_count": int(cnt or 0),
            }

    all_items = sorted(merged.values(), key=lambda x: (-x["employee_count"], x["name"].lower()))
    if p.search and p.search.strip():
        q = p.search.strip().lower()
        all_items = [item for item in all_items if q in item["name"].lower()]

    total = len(all_items)
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No designations matched your query.", pagination=pagination)

    start = (p.page - 1) * p.limit
    page_items = all_items[start : start + p.limit]
    table_rows = [[item["name"], item["employee_count"], item["description"] or "-"] for item in page_items]

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} designation(s) (showing {len(page_items)} on page {p.page}).",
        data={"designations": page_items, "total": total},
        tables=[
            ToolTable(
                title="Designations",
                headers=["Designation", "Employees", "Description"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(page_items),
    )


# ---------------------------------------------------------------------------
# 8. recruitment.list_jobs
# ---------------------------------------------------------------------------


async def recruitment_list_jobs(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[RecruitmentListJobsInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List tenant job postings with batched application counts."""
    module = "recruitment"
    tool_name = "recruitment.list_jobs"
    p = validate_params(params, RecruitmentListJobsInput)

    if ctx.is_super_admin or not ctx.company_id or not ctx.can_access_recruitment():
        return denied_output(
            ctx, module, tool_name, "Access denied: Recruitment permissions are required to view job openings."
        )

    filters: list[Any] = [
        Job.company_id == ctx.company_id,
        Job.is_deleted == False,  # noqa: E712
    ]
    if p.status and p.status.strip().lower() not in {"", "all"}:
        st_upper = p.status.strip().upper()
        if st_upper in {"OPEN", "ACTIVE", "PUBLISHED"}:
            filters.append(func.upper(Job.status).in_(["OPEN", "ACTIVE", "PUBLISHED"]))
        else:
            filters.append(func.upper(Job.status) == st_upper)
    if p.department and p.department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Job.department)) == p.department.strip().lower())
    if p.search and p.search.strip():
        pat = f"%{p.search.strip()}%"
        filters.append(or_(Job.title.ilike(pat), Job.department.ilike(pat), Job.designation.ilike(pat)))

    total = int((await session.execute(select(func.count(Job.id)).where(and_(*filters)))).scalar() or 0)
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No job postings matched your criteria.", pagination=pagination)

    offset = (p.page - 1) * p.limit
    jobs = list(
        (
            await session.execute(
                select(Job)
                .where(and_(*filters))
                .order_by(Job.created_at.desc(), Job.id.asc())
                .limit(p.limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    job_ids = [j.id for j in jobs]
    app_counts: dict[uuid.UUID, int] = {}
    if job_ids:
        cnt_rows = (
            await session.execute(
                select(Application.job_id, func.count(Application.id))
                .where(Application.job_id.in_(job_ids))
                .group_by(Application.job_id)
            )
        ).all()
        app_counts = {jid: int(cnt or 0) for jid, cnt in cnt_rows}

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for job in jobs:
        apps = app_counts.get(job.id, 0)
        items.append({
            "id": str(job.id),
            "title": job.title,
            "department": job.department,
            "designation": job.designation,
            "employment_type": job.employment_type,
            "location": job.location,
            "vacancies": job.vacancies,
            "status": job.status,
            "applications_count": apps,
            "application_deadline": job.application_deadline.isoformat() if job.application_deadline else None,
        })
        table_rows.append([
            job.title,
            job.department,
            job.employment_type,
            job.status,
            job.vacancies,
            apps,
            job.location,
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} job posting(s) (showing {len(items)} on page {p.page}).",
        data={"jobs": items, "total": total},
        tables=[
            ToolTable(
                title="Job Postings",
                headers=["Title", "Department", "Type", "Status", "Vacancies", "Applications", "Location"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 9. recruitment.pipeline_summary
# ---------------------------------------------------------------------------


async def recruitment_pipeline_summary(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[RecruitmentPipelineSummaryInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Summarize candidate pipeline stages, upcoming interviews, pending requisitions & offers (PII redacted)."""
    module = "recruitment"
    tool_name = "recruitment.pipeline_summary"
    p = validate_params(params, RecruitmentPipelineSummaryInput)

    if ctx.is_super_admin or not ctx.company_id or not ctx.can_access_recruitment():
        return denied_output(
            ctx, module, tool_name, "Access denied: Recruitment permissions are required to view pipeline data."
        )

    app_filters: list[Any] = [
        Job.company_id == ctx.company_id,
        Job.is_deleted == False,  # noqa: E712
        or_(Application.company_id == ctx.company_id, Application.company_id.is_(None)),
    ]
    if p.job_id:
        jid = parse_uuid(p.job_id)
        if jid is None:
            return empty_output(ctx, module, tool_name, f"Invalid job ID '{p.job_id}'.")
        app_filters.append(Application.job_id == jid)
    if p.department and p.department.strip().lower() not in {"", "all"}:
        app_filters.append(func.lower(func.trim(Job.department)) == p.department.strip().lower())

    stage_rows = (
        await session.execute(
            select(Application.status, func.count(Application.id))
            .select_from(Application)
            .join(Job, Application.job_id == Job.id)
            .where(and_(*app_filters))
            .group_by(Application.status)
        )
    ).all()
    stage_breakdown = {str(st or "UNKNOWN"): int(cnt or 0) for st, cnt in stage_rows}
    total_apps = sum(stage_breakdown.values())

    list_filters = list(app_filters)
    if p.stage and p.stage.strip().lower() not in {"", "all"}:
        list_filters.append(func.upper(Application.status) == p.stage.strip().upper())

    filtered_total = int(
        (
            await session.execute(
                select(func.count(Application.id))
                .select_from(Application)
                .join(Job, Application.job_id == Job.id)
                .where(and_(*list_filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, filtered_total)

    offset = (p.page - 1) * p.limit
    cand_rows = (
        await session.execute(
            select(
                Application.id,
                Application.first_name,
                Application.last_name,
                Application.status,
                Application.created_at,
                Job.title,
                Job.department,
            )
            .select_from(Application)
            .join(Job, Application.job_id == Job.id)
            .where(and_(*list_filters))
            .order_by(Application.created_at.desc(), Application.id.asc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    candidates: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for app_id, f_name, l_name, stage, created_at, job_title, job_dept in cand_rows:
        # PII redacted: candidate name + stage + job title ONLY (no email/phone/resume/CTC)
        last_initial = f"{l_name.strip()[0]}." if l_name and l_name.strip() else ""
        display_name = f"{(f_name or '').strip()} {last_initial}".strip() or "Candidate"
        candidates.append({
            "application_id": str(app_id),
            "candidate_name": display_name,
            "stage": stage,
            "job_title": job_title,
            "department": job_dept,
            "applied_at": created_at.date().isoformat() if created_at else None,
        })
        table_rows.append([
            display_name,
            job_title,
            job_dept,
            stage,
            created_at.date().isoformat() if created_at else "N/A",
        ])

    upcoming_interviews: list[dict[str, Any]] = []
    if p.include_interviews:
        today = company_today(ctx)
        iv_rows = (
            await session.execute(
                select(
                    InterviewSchedule.interview_date,
                    InterviewSchedule.interview_time,
                    InterviewSchedule.mode,
                    InterviewRound.round_name,
                    Application.first_name,
                    Application.last_name,
                    Job.title,
                )
                .select_from(InterviewSchedule)
                .join(Interview, InterviewSchedule.interview_id == Interview.id)
                .join(InterviewRound, InterviewSchedule.round_id == InterviewRound.id)
                .join(Application, Interview.application_id == Application.id)
                .join(Job, Application.job_id == Job.id)
                .where(
                    Job.company_id == ctx.company_id,
                    Job.is_deleted == False,  # noqa: E712
                    InterviewSchedule.interview_date >= today,
                )
                .order_by(InterviewSchedule.interview_date.asc(), InterviewSchedule.interview_time.asc())
                .limit(20)
            )
        ).all()
        for iv_date, iv_time, mode, r_name, f_name, l_name, j_title in iv_rows:
            last_initial = f"{l_name.strip()[0]}." if l_name and l_name.strip() else ""
            upcoming_interviews.append({
                "date": iv_date.isoformat() if iv_date else None,
                "time": iv_time.strftime("%H:%M") if iv_time else None,
                "mode": mode,
                "round": r_name,
                "candidate_name": f"{(f_name or '').strip()} {last_initial}".strip(),
                "job_title": j_title,
            })

    pending_requisitions: list[dict[str, Any]] = []
    if p.include_requisitions:
        # JobRequisition has no company_id column; scope strictly via requester User.company_id
        req_rows = (
            await session.execute(
                select(JobRequisition)
                .join(User, JobRequisition.requested_by == User.id)
                .where(
                    User.company_id == ctx.company_id,
                    func.upper(JobRequisition.status) == "PENDING",
                )
                .order_by(JobRequisition.created_at.desc())
                .limit(20)
            )
        ).scalars().all()
        pending_requisitions = [
            {
                "id": str(r.id),
                "title": r.title,
                "department": r.department,
                "vacancies": r.vacancies,
                "status": r.status,
            }
            for r in req_rows
        ]

    offer_summary: dict[str, int] = {}
    if p.include_offers:
        off_rows = (
            await session.execute(
                select(Offer.status, func.count(Offer.id))
                .select_from(Offer)
                .join(Application, Offer.application_id == Application.id)
                .join(Job, Application.job_id == Job.id)
                .where(
                    Job.company_id == ctx.company_id,
                    or_(Offer.company_id == ctx.company_id, Offer.company_id.is_(None)),
                )
                .group_by(Offer.status)
            )
        ).all()
        offer_summary = {str(st or "UNKNOWN"): int(cnt or 0) for st, cnt in off_rows}

    if total_apps == 0 and not upcoming_interviews and not pending_requisitions and not offer_summary:
        return empty_output(ctx, module, tool_name, "No recruitment pipeline activity found.", pagination=pagination)

    chart_data = [{"stage": st, "count": cnt} for st, cnt in stage_breakdown.items()]
    return ok_output(
        ctx,
        module,
        tool_name,
        (
            f"Recruitment pipeline: {total_apps} application(s), "
            f"{len(upcoming_interviews)} upcoming interview(s), "
            f"{len(pending_requisitions)} pending requisition(s)."
        ),
        data={
            "total_applications": total_apps,
            "stage_breakdown": stage_breakdown,
            "candidates": candidates,
            "upcoming_interviews": upcoming_interviews,
            "pending_requisitions": pending_requisitions,
            "offer_summary": offer_summary,
        },
        tables=[
            ToolTable(
                title="Candidate Pipeline",
                headers=["Candidate", "Job Title", "Department", "Stage", "Applied Date"],
                rows=table_rows,
                total=filtered_total,
            )
        ],
        charts=[ToolChart(title="Applications by Stage", chart_type="bar", data=chart_data)],
        pagination=pagination,
        result_count=len(candidates),
    )


# ---------------------------------------------------------------------------
# 10. onboarding.list_pending
# ---------------------------------------------------------------------------


async def onboarding_list_pending(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[OnboardingListPendingInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List pending onboarding tasks/steps and upcoming joiners in caller's authorized scope."""
    module = "onboarding"
    tool_name = "onboarding.list_pending"
    p = validate_params(params, OnboardingListPendingInput)

    scope, visible_ids = resolve_directory_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    role = (ctx.operational_role or "").strip().lower()
    it_only = role == "it_admin" and not is_hr_or_exec(ctx)
    warnings: list[str] = []

    if it_only and p.category and p.category.strip().upper() != "IT":
        warnings.append("IT Admin scope restricts onboarding checklists to IT tasks only.")

    emp_filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if scope == "self":
        if not ctx.employee_id:
            return empty_output(ctx, module, tool_name, "No employee profile linked to your account.")
        emp_filters.append(Employee.id == ctx.employee_id)
    elif scope == "team":
        if not visible_ids:
            return empty_output(ctx, module, tool_name, "No employees found in your team.")
        emp_filters.append(Employee.id.in_(list(visible_ids)))

    if p.employee_id:
        parsed = parse_uuid(p.employee_id)
        if parsed is not None:
            emp_filters.append(Employee.id == parsed)
        else:
            emp_filters.append(func.upper(Employee.employee_id) == p.employee_id.strip().upper())

    task_filters: list[Any] = [
        OnboardingTaskChecklist.company_id == ctx.company_id,
        func.upper(OnboardingTaskChecklist.status) != "COMPLETED",
        *emp_filters,
    ]
    if it_only:
        task_filters.append(func.upper(OnboardingTaskChecklist.category) == "IT")
    elif p.category and p.category.strip().lower() not in {"", "all"}:
        task_filters.append(func.upper(OnboardingTaskChecklist.category) == p.category.strip().upper())

    total_tasks = int(
        (
            await session.execute(
                select(func.count(OnboardingTaskChecklist.id))
                .select_from(OnboardingTaskChecklist)
                .join(Employee, OnboardingTaskChecklist.employee_id == Employee.id)
                .where(and_(*task_filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total_tasks)

    offset = (p.page - 1) * p.limit
    task_rows = (
        await session.execute(
            select(
                OnboardingTaskChecklist,
                Employee.employee_id,
                Employee.first_name,
                Employee.last_name,
                Employee.department,
                Employee.joining_date,
            )
            .join(Employee, OnboardingTaskChecklist.employee_id == Employee.id)
            .where(and_(*task_filters))
            .order_by(OnboardingTaskChecklist.due_date.asc(), OnboardingTaskChecklist.created_at.desc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    tasks: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for task, emp_code, f_name, l_name, dept, join_date in task_rows:
        e_name = f"{f_name or ''} {l_name or ''}".strip()
        tasks.append({
            "task_id": str(task.id),
            "employee_id": emp_code,
            "employee_name": e_name,
            "department": dept,
            "category": task.category,
            "title": task.title,
            "status": task.status,
            "due_date": task.due_date.isoformat() if task.due_date else None,
            "joining_date": join_date.isoformat() if join_date else None,
        })
        table_rows.append([
            emp_code,
            e_name,
            dept,
            task.category,
            task.title,
            task.status,
            task.due_date.isoformat() if task.due_date else "N/A",
        ])

    hr_steps: list[dict[str, Any]] = []
    if not it_only and (not p.category or p.category.strip().upper() == "HR"):
        step_rows = (
            await session.execute(
                select(
                    EmployeeOnboarding.step_name,
                    EmployeeOnboarding.status,
                    EmployeeOnboarding.completion_percentage,
                    Employee.employee_id,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.department,
                )
                .join(Employee, EmployeeOnboarding.employee_id == Employee.id)
                .where(
                    and_(
                        *emp_filters,
                        EmployeeOnboarding.is_completed == False,  # noqa: E712
                        func.upper(EmployeeOnboarding.status) != "COMPLETED",
                    )
                )
                .order_by(EmployeeOnboarding.step_order.asc())
                .limit(20)
            )
        ).all()
        for step_name, st, pct, emp_code, f_name, l_name, dept in step_rows:
            hr_steps.append({
                "employee_id": emp_code,
                "employee_name": f"{f_name or ''} {l_name or ''}".strip(),
                "department": dept,
                "step_name": step_name,
                "status": st,
                "completion_percentage": float(pct or 0),
            })

    upcoming_joiners: list[dict[str, Any]] = []
    if p.include_upcoming_joiners:
        today = company_today(ctx)
        up_rows = (
            await session.execute(
                select(Employee)
                .options(load_only(*SAFE_EMPLOYEE_COLUMNS))
                .where(and_(*emp_filters, Employee.joining_date >= today))
                .order_by(Employee.joining_date.asc())
                .limit(20)
            )
        ).scalars().all()
        upcoming_joiners = [
            {
                "employee_id": e.employee_id,
                "name": emp_full_name(e),
                "department": e.department,
                "designation": e.designation,
                "joining_date": e.joining_date.isoformat() if e.joining_date else None,
            }
            for e in up_rows
        ]

    if total_tasks == 0 and not hr_steps and not upcoming_joiners:
        return empty_output(
            ctx,
            module,
            tool_name,
            "No pending onboarding tasks or upcoming joiners found.",
            pagination=pagination,
            warnings=warnings,
        )

    return ok_output(
        ctx,
        module,
        tool_name,
        (
            f"Found {total_tasks} pending onboarding checklist task(s), "
            f"{len(hr_steps)} pending onboarding step(s), and {len(upcoming_joiners)} upcoming joiner(s)."
        ),
        data={
            "pending_tasks": tasks,
            "pending_steps": hr_steps,
            "upcoming_joiners": upcoming_joiners,
            "total_tasks": total_tasks,
        },
        tables=[
            ToolTable(
                title="Pending Onboarding Tasks",
                headers=["Employee ID", "Employee Name", "Department", "Category", "Task", "Status", "Due Date"],
                rows=table_rows,
                total=total_tasks,
            )
        ],
        pagination=pagination,
        warnings=warnings,
        result_count=len(tasks) + len(hr_steps),
    )


# ---------------------------------------------------------------------------
# 11. onboarding.joining_summary
# ---------------------------------------------------------------------------


async def onboarding_joining_summary(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[OnboardingJoiningSummaryInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Summarize employees who joined in a date range (company timezone) plus upcoming joiners."""
    module = "onboarding"
    tool_name = "onboarding.joining_summary"
    p = validate_params(params, OnboardingJoiningSummaryInput)

    scope, visible_ids = resolve_directory_scope(ctx)
    if scope in ("none", "self") or not ctx.company_id:
        return denied_output(
            ctx, module, tool_name, "Access denied: Joining summary requires manager or admin privileges."
        )

    today = company_today(ctx)
    start_date = p.joined_from or today.replace(day=1)
    end_date = p.joined_to or today
    if start_date > end_date:
        start_date, end_date = end_date, start_date

    base_filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if not _apply_scope_filter(base_filters, scope, visible_ids):
        return empty_output(ctx, module, tool_name, "No employees found in your scope.")
    if p.department and p.department.strip().lower() not in {"", "all"}:
        base_filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    joined_filters = list(base_filters) + [
        Employee.joining_date >= start_date,
        Employee.joining_date <= end_date,
    ]
    total_joined = int((await session.execute(select(func.count(Employee.id)).where(and_(*joined_filters)))).scalar() or 0)
    pagination = build_pagination(p.page, p.limit, total_joined)

    offset = (p.page - 1) * p.limit
    joined_emps = list(
        (
            await session.execute(
                select(Employee)
                .options(load_only(*SAFE_EMPLOYEE_COLUMNS))
                .where(and_(*joined_filters))
                .order_by(Employee.joining_date.desc(), Employee.first_name.asc())
                .limit(p.limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    dept_rows = (
        await session.execute(
            select(Employee.department, func.count(Employee.id))
            .where(and_(*joined_filters))
            .group_by(Employee.department)
            .order_by(func.count(Employee.id).desc())
        )
    ).all()
    dept_chart = [{"department": d or "Unassigned", "count": int(c or 0)} for d, c in dept_rows]

    upcoming_joiners: list[dict[str, Any]] = []
    if p.include_upcoming:
        up_emps = list(
            (
                await session.execute(
                    select(Employee)
                    .options(load_only(*SAFE_EMPLOYEE_COLUMNS))
                    .where(and_(*base_filters, Employee.joining_date > today))
                    .order_by(Employee.joining_date.asc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        upcoming_joiners = [
            {
                "employee_id": e.employee_id,
                "name": emp_full_name(e),
                "department": e.department,
                "designation": e.designation,
                "joining_date": e.joining_date.isoformat() if e.joining_date else None,
            }
            for e in up_emps
        ]

    joined_items = []
    table_rows = []
    for emp in joined_emps:
        name = emp_full_name(emp)
        j_str = emp.joining_date.isoformat() if emp.joining_date else None
        joined_items.append({
            "employee_id": emp.employee_id,
            "name": name,
            "department": emp.department,
            "designation": emp.designation,
            "employment_type": emp.employment_type,
            "joining_date": j_str,
        })
        table_rows.append([emp.employee_id, name, emp.department, emp.designation, emp.employment_type, j_str or "N/A"])

    if total_joined == 0 and not upcoming_joiners:
        return empty_output(
            ctx,
            module,
            tool_name,
            f"No joiners recorded between {start_date.isoformat()} and {end_date.isoformat()} and no upcoming joiners.",
            pagination=pagination,
        )

    return ok_output(
        ctx,
        module,
        tool_name,
        (
            f"{total_joined} employee(s) joined between {start_date.isoformat()} and {end_date.isoformat()}, "
            f"and {len(upcoming_joiners)} upcoming joiner(s) scheduled."
        ),
        data={
            "period_start": start_date.isoformat(),
            "period_end": end_date.isoformat(),
            "total_joined": total_joined,
            "joined_employees": joined_items,
            "upcoming_joiners": upcoming_joiners,
        },
        tables=[
            ToolTable(
                title="New Joiners",
                headers=["Employee ID", "Employee Name", "Department", "Designation", "Employment Type", "Joining Date"],
                rows=table_rows,
                total=total_joined,
            )
        ],
        charts=[ToolChart(title="New Joiners by Department", chart_type="bar", data=dept_chart)],
        pagination=pagination,
        result_count=len(joined_items),
    )
