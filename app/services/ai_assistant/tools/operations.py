"""Read-only AI Assistant tools for Performance, Assets, Docs, Exit, Support, Org & Platform (Modules 8-16)."""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import timedelta
from typing import Any, Optional

from sqlalchemy import and_, case, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload

from app.models.asset.asset import Asset
from app.models.calendar.holiday import HolidayCalendar
from app.models.company import Company
from app.models.core_modules import Holiday
from app.models.department import Department
from app.models.document.category import DocumentCategory
from app.models.employee import Employee
from app.models.employee_document import EmployeeDocument
from app.models.employee_onboarding import OnboardingTaskChecklist
from app.models.exit import (
    AssetReturn,
    ClearanceRequest,
    DepartmentalClearance,
    EmployeeExit,
    ExitInterview,
    FnfSettlement,
    KnowledgeTransfer,
)
from app.models.generated_goal import GeneratedGoal
from app.models.helpdesk import HelpdeskTicket
from app.models.leave import LeaveRequest
from app.models.lms import LMSEnrollment
from app.models.onboarding import CompanySettings
from app.models.payroll import StatutoryComplianceConfig
from app.models.performance import (
    EmployeePerformanceGoal,
    PerformanceCycleV2,
    PerformanceReview,
    PerformanceReview360,
    PerformanceReviewCycle,
    TrainingAssignment,
)
from app.models.policy import CompanyPolicyChunk, CompanyPolicyDocument
from app.models.recruitment import Job
from app.models.security_setting import SecurityPolicy
from app.models.settings_models import DocumentSettings, LeaveSettings
from app.models.shift import Shift
from app.models.subscription import Subscription
from app.models.user import User
from app.repositories.policy_ai_repository import lexical_relevance, tokenize_terms
from app.services.ai_assistant.schemas import (
    AISecurityContextProtocol,
    AnalyticsWorkforceSummaryInput,
    AssetsListAssignedInput,
    AssetsListPendingReturnsInput,
    DocumentsListExpiringInput,
    DocumentsListPendingInput,
    NoticePeriodListActiveInput,
    OffboardingListPendingInput,
    OrganizationGetSettingsInput,
    PerformanceListPendingReviewsInput,
    PlatformGetSummaryInput,
    ResignationListActiveInput,
    SupportListTicketsInput,
    TerminationListInProgressInput,
    ToolChart,
    ToolCitation,
    ToolExecutionOutput,
    ToolTable,
)
from app.services.ai_assistant.tools import (
    SAFE_EMPLOYEE_COLUMNS,
    build_pagination,
    company_today,
    denied_output,
    emp_full_name,
    empty_output,
    extract_policy_snippet,
    is_hr_or_exec,
    ok_output,
    parse_uuid,
    resolve_directory_scope,
    resolve_hr_scope,
    validate_params,
)
from app.services.ai_assistant.tools.time_and_pay import evaluate_daily_attendance
from app.services.helpdesk_sla_service import HelpdeskSLAService
from app.services.policy_service import PolicyGovernanceService

_OFFBOARDING_STATUSES = [
    "HR_APPROVED",
    "NOTICE_PERIOD",
    "KNOWLEDGE_TRANSFER_PENDING",
    "ASSET_RETURN_PENDING",
    "NO_DUES_PENDING",
    "EXIT_INTERVIEW_PENDING",
    "FNF_PENDING",
    "FNF_FINALIZED",
    "SETTLED",
]
_TERMINATION_TYPES = ["termination", "layoff", "probation_failure"]


# ---------------------------------------------------------------------------
# 22. performance.list_pending_reviews
# ---------------------------------------------------------------------------


async def performance_list_pending_reviews(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[PerformanceListPendingReviewsInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List pending and completed performance reviews, goals, and mandatory training assignments."""
    module = "performance"
    tool_name = "performance.list_pending_reviews"
    p = validate_params(params, PerformanceListPendingReviewsInput)

    scope, visible_ids = resolve_hr_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    emp_filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if scope in ("team", "self"):
        id_list = list(visible_ids or frozenset())
        if not id_list:
            return empty_output(ctx, module, tool_name, "No employees found in your performance scope.")
        emp_filters.append(Employee.id.in_(id_list))
    if p.department and p.department.strip().lower() not in {"", "all"}:
        emp_filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    # 1. PerformanceReview (legacy v1) status counts + rows
    v1_rows = (
        await session.execute(
            select(
                PerformanceReview.id,
                PerformanceReview.status,
                PerformanceReviewCycle.name.label("cycle_name"),
                PerformanceReviewCycle.end_date,
                Employee.employee_id,
                Employee.first_name,
                Employee.last_name,
                Employee.department,
            )
            .select_from(PerformanceReview)
            .join(PerformanceReviewCycle, PerformanceReview.cycle_id == PerformanceReviewCycle.id)
            .join(Employee, PerformanceReview.employee_id == Employee.id)
            .where(and_(*emp_filters))
            .order_by(PerformanceReviewCycle.end_date.desc())
        )
    ).all()

    # 2. PerformanceReview360 (v2) tenant-scoped
    v2_rows = (
        await session.execute(
            select(
                PerformanceReview360.id,
                PerformanceReview360.status,
                PerformanceReview360.review_type,
                PerformanceCycleV2.name.label("cycle_name"),
                PerformanceCycleV2.end_date,
                Employee.employee_id,
                Employee.first_name,
                Employee.last_name,
                Employee.department,
            )
            .select_from(PerformanceReview360)
            .join(PerformanceCycleV2, PerformanceReview360.cycle_id == PerformanceCycleV2.id)
            .join(Employee, PerformanceReview360.employee_id == Employee.id)
            .where(and_(*emp_filters, PerformanceReview360.company_id == ctx.company_id))
            .order_by(PerformanceCycleV2.end_date.desc())
        )
    ).all()

    all_reviews: list[dict[str, Any]] = []
    pending_count = 0
    completed_count = 0

    for r_id, st, cyc_name, end_d, emp_code, f_name, l_name, dept in v1_rows:
        st_upper = (st or "DRAFT").upper()
        is_completed = st_upper == "COMPLETED"
        if is_completed:
            completed_count += 1
        else:
            pending_count += 1
        all_reviews.append({
            "review_id": str(r_id),
            "source": "review",
            "cycle": cyc_name,
            "review_type": "Standard",
            "employee_id": emp_code,
            "employee_name": f"{f_name or ''} {l_name or ''}".strip(),
            "department": dept,
            "status": st_upper,
            "is_pending": not is_completed,
            "due_date": end_d.isoformat() if end_d else None,
        })

    for r_id, st, r_type, cyc_name, end_d, emp_code, f_name, l_name, dept in v2_rows:
        st_upper = (st or "DRAFT").upper()
        is_completed = st_upper in {"SUBMITTED", "COMPLETED"}
        if is_completed:
            completed_count += 1
        else:
            pending_count += 1
        all_reviews.append({
            "review_id": str(r_id),
            "source": "review_360",
            "cycle": cyc_name,
            "review_type": r_type,
            "employee_id": emp_code,
            "employee_name": f"{f_name or ''} {l_name or ''}".strip(),
            "department": dept,
            "status": st_upper,
            "is_pending": not is_completed,
            "due_date": end_d.isoformat() if end_d else None,
        })

    # Optional status filtering for display table
    req_status = (p.status or "PENDING").strip().upper()
    if req_status == "PENDING":
        filtered_reviews = [r for r in all_reviews if r["is_pending"]]
    elif req_status == "ALL":
        filtered_reviews = all_reviews
    else:
        filtered_reviews = [r for r in all_reviews if r["status"] == req_status]

    total = len(filtered_reviews)
    pagination = build_pagination(p.page, p.limit, total)
    start = (p.page - 1) * p.limit
    page_items = filtered_reviews[start : start + p.limit]

    goals_summary: dict[str, int] = {}
    if p.include_goals:
        g_rows = (
            await session.execute(
                select(EmployeePerformanceGoal.status, func.count(EmployeePerformanceGoal.id))
                .join(Employee, EmployeePerformanceGoal.employee_id == Employee.id)
                .where(and_(*emp_filters))
                .group_by(EmployeePerformanceGoal.status)
            )
        ).all()
        for st, cnt in g_rows:
            goals_summary[str(st or "PENDING").upper()] = goals_summary.get(str(st or "PENDING").upper(), 0) + int(cnt or 0)

        gg_rows = (
            await session.execute(
                select(GeneratedGoal.status, func.count(GeneratedGoal.id))
                .join(Employee, GeneratedGoal.employee_id == Employee.id)
                .where(and_(*emp_filters, GeneratedGoal.company_id == ctx.company_id))
                .group_by(GeneratedGoal.status)
            )
        ).all()
        for st, cnt in gg_rows:
            goals_summary[str(st or "ACTIVE").upper()] = goals_summary.get(str(st or "ACTIVE").upper(), 0) + int(cnt or 0)

    training_summary: dict[str, int] = {}
    if p.include_training:
        lms_rows = (
            await session.execute(
                select(LMSEnrollment.status, func.count(LMSEnrollment.id))
                .join(Employee, LMSEnrollment.employee_id == Employee.id)
                .where(and_(*emp_filters, LMSEnrollment.company_id == ctx.company_id))
                .group_by(LMSEnrollment.status)
            )
        ).all()
        for st, cnt in lms_rows:
            k = str(st or "ASSIGNED").upper()
            training_summary[k] = training_summary.get(k, 0) + int(cnt or 0)

        ta_rows = (
            await session.execute(
                select(TrainingAssignment.status, func.count(TrainingAssignment.id))
                .join(Employee, TrainingAssignment.employee_id == Employee.id)
                .where(and_(*emp_filters, TrainingAssignment.company_id == ctx.company_id))
                .group_by(TrainingAssignment.status)
            )
        ).all()
        for st, cnt in ta_rows:
            k = str(st or "ASSIGNED").upper()
            training_summary[k] = training_summary.get(k, 0) + int(cnt or 0)

    if not all_reviews and not goals_summary and not training_summary:
        return empty_output(ctx, module, tool_name, "No performance reviews, goals, or training assignments found.", pagination=pagination)

    table_rows = [
        [r["employee_id"], r["employee_name"], r["department"], r["cycle"], r["review_type"], r["status"], r["due_date"] or "N/A"]
        for r in page_items
    ]

    return ok_output(
        ctx,
        module,
        tool_name,
        (
            f"Performance overview ({scope} scope): {pending_count} pending review(s), "
            f"{completed_count} completed review(s)."
        ),
        data={
            "scope": scope,
            "pending_reviews_count": pending_count,
            "completed_reviews_count": completed_count,
            "reviews": page_items,
            "goals_summary": goals_summary,
            "training_summary": training_summary,
        },
        tables=[
            ToolTable(
                title="Performance Reviews",
                headers=["Employee ID", "Employee Name", "Department", "Cycle", "Type", "Status", "Due Date"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(page_items),
    )


# ---------------------------------------------------------------------------
# 23. assets.list_assigned
# ---------------------------------------------------------------------------


async def assets_list_assigned(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[AssetsListAssignedInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List company assets with department allocation counts and role-based cost redaction."""
    module = "assets"
    tool_name = "assets.list_assigned"
    p = validate_params(params, AssetsListAssignedInput)

    if ctx.is_super_admin or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    has_org_assets = ctx.can_access_assets_org()
    role = (ctx.operational_role or "").strip().lower()
    can_view_cost = has_org_assets and role in {"hr_admin", "it_admin", "executive", "company_admin", "admin"}

    filters: list[Any] = [
        Asset.company_id == ctx.company_id,
        Asset.is_deleted == False,  # noqa: E712
    ]

    if has_org_assets:
        scope = "org"
    elif role == "manager":
        scope = "team"
        team_ids = list(ctx.team_employee_ids or frozenset())
        if not team_ids:
            return empty_output(ctx, module, tool_name, "No employees found in your team.")
        if p.status and p.status.strip().lower() == "available":
            return denied_output(
                ctx, module, tool_name, "Access denied: Viewing unassigned inventory requires IT or HR Admin permissions."
            )
        filters.append(Asset.employee_id.in_(team_ids))
    else:
        scope = "self"
        if not ctx.employee_id:
            return empty_output(ctx, module, tool_name, "No employee profile linked to your account.")
        if p.status and p.status.strip().lower() == "available":
            return denied_output(
                ctx, module, tool_name, "Access denied: You can only view assets assigned to you."
            )
        filters.append(Asset.employee_id == ctx.employee_id)

    if p.mine:
        if not ctx.employee_id:
            return empty_output(ctx, module, tool_name, "No employee profile linked to your account.")
        filters.append(Asset.employee_id == ctx.employee_id)
    elif p.employee_id:
        parsed = parse_uuid(p.employee_id)
        if scope == "self" and parsed != ctx.employee_id and p.employee_id.strip().upper() != (ctx.employee_code or "").upper():
            return denied_output(ctx, module, tool_name, "Access denied: You can only view your own assigned assets.")
        if parsed is not None:
            if scope == "team" and parsed not in (ctx.team_employee_ids or frozenset()):
                return denied_output(ctx, module, tool_name, "Access denied: Employee is outside your reporting team.")
            filters.append(Asset.employee_id == parsed)
        else:
            filters.append(func.upper(Employee.employee_id) == p.employee_id.strip().upper())

    if p.status and p.status.strip().lower() not in {"", "all"}:
        filters.append(func.lower(Asset.status) == p.status.strip().lower())
    elif not has_org_assets or p.mine:
        filters.append(func.lower(Asset.status) == "assigned")

    if p.category and p.category.strip().lower() not in {"", "all"}:
        filters.append(func.lower(Asset.category) == p.category.strip().lower())
    if p.department and p.department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    total = int(
        (
            await session.execute(
                select(func.count(Asset.id))
                .select_from(Asset)
                .outerjoin(Employee, Asset.employee_id == Employee.id)
                .where(and_(*filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No matching assets found.", pagination=pagination)

    offset = (p.page - 1) * p.limit
    rows = (
        await session.execute(
            select(
                Asset,
                Employee.employee_id.label("emp_code"),
                Employee.first_name,
                Employee.last_name,
                Employee.department,
            )
            .outerjoin(Employee, Asset.employee_id == Employee.id)
            .where(and_(*filters))
            .order_by(Asset.assigned_at.desc(), Asset.tag.asc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    dept_allocation: list[dict[str, Any]] = []
    if p.include_department_summary and scope in ("org", "team"):
        dept_rows = (
            await session.execute(
                select(Employee.department, func.count(Asset.id))
                .select_from(Asset)
                .join(Employee, Asset.employee_id == Employee.id)
                .where(and_(*filters))
                .group_by(Employee.department)
                .order_by(func.count(Asset.id).desc())
            )
        ).all()
        dept_allocation = [{"department": d or "Unassigned", "asset_count": int(c or 0)} for d, c in dept_rows]

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for asset, emp_code, f_name, l_name, dept in rows:
        assignee = f"{f_name or ''} {l_name or ''}".strip() if emp_code else "Unassigned"
        item: dict[str, Any] = {
            "id": str(asset.id),
            "tag": asset.tag,
            "name": asset.name,
            "category": asset.category,
            "brand": asset.brand,
            "model": asset.model,
            "status": asset.status,
            "assigned_to_code": emp_code,
            "assigned_to_name": assignee,
            "department": dept,
            "assigned_at": asset.assigned_at.date().isoformat() if asset.assigned_at else None,
            "warranty_until": asset.warranty_until.isoformat() if asset.warranty_until else None,
        }
        if can_view_cost:
            item["purchase_cost"] = float(asset.purchase_cost) if asset.purchase_cost is not None else None
        items.append(item)
        table_rows.append([
            asset.tag,
            asset.name,
            asset.category,
            asset.status,
            f"{assignee} ({emp_code})" if emp_code else "Unassigned",
            dept or "-",
            asset.assigned_at.date().isoformat() if asset.assigned_at else "-",
        ])

    charts = (
        [ToolChart(title="Assets Allocated by Department", chart_type="bar", data=dept_allocation)]
        if dept_allocation
        else []
    )
    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} asset(s) (showing {len(items)} on page {p.page}).",
        data={"assets": items, "department_allocation": dept_allocation, "total": total, "scope": scope},
        tables=[
            ToolTable(
                title="Company Assets",
                headers=["Asset Tag", "Asset Name", "Category", "Status", "Assigned To", "Department", "Assigned Date"],
                rows=table_rows,
                total=total,
            )
        ],
        charts=charts,
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 24. assets.list_pending_returns
# ---------------------------------------------------------------------------


async def assets_list_pending_returns(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[AssetsListPendingReturnsInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List pending exit asset returns and assigned hardware held by exiting/notice-period employees."""
    module = "assets"
    tool_name = "assets.list_pending_returns"
    p = validate_params(params, AssetsListPendingReturnsInput)

    if ctx.is_super_admin or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    role = (ctx.operational_role or "").strip().lower()
    if ctx.can_access_assets_org() or is_hr_or_exec(ctx):
        scope = "org"
        visible_ids: Optional[frozenset[uuid.UUID]] = None
    elif role == "manager":
        scope = "team"
        visible_ids = frozenset(ctx.team_employee_ids or frozenset())
    elif ctx.employee_id:
        scope = "self"
        visible_ids = frozenset({ctx.employee_id})
    else:
        return denied_output(ctx, module, tool_name, "Access denied.")

    emp_filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if scope in ("team", "self"):
        if not visible_ids:
            return empty_output(ctx, module, tool_name, "No employees found in your scope.")
        emp_filters.append(Employee.id.in_(list(visible_ids)))
    if p.department and p.department.strip().lower() not in {"", "all"}:
        emp_filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    # 1. Explicit AssetReturn rows in PENDING status
    ar_rows = (
        await session.execute(
            select(
                AssetReturn.id,
                AssetReturn.asset_name,
                AssetReturn.return_status,
                EmployeeExit.id.label("exit_id"),
                EmployeeExit.last_working_date,
                EmployeeExit.status.label("exit_status"),
                Employee.employee_id.label("emp_code"),
                Employee.first_name,
                Employee.last_name,
                Employee.department,
            )
            .select_from(AssetReturn)
            .join(EmployeeExit, AssetReturn.exit_id == EmployeeExit.id)
            .join(Employee, EmployeeExit.employee_id == Employee.id)
            .where(
                and_(
                    *emp_filters,
                    EmployeeExit.company_id == ctx.company_id,
                    EmployeeExit.is_deleted == False,  # noqa: E712
                    func.upper(EmployeeExit.status) != "CANCELLED",
                    func.upper(AssetReturn.return_status) == "PENDING",
                )
            )
            .order_by(EmployeeExit.last_working_date.asc())
        )
    ).all()

    # 2. Physical Asset rows still assigned to employees in active exit or NOTICE_PERIOD
    active_exit_emp_ids_subq = select(EmployeeExit.employee_id).where(
        EmployeeExit.company_id == ctx.company_id,
        EmployeeExit.is_deleted == False,  # noqa: E712
        func.upper(EmployeeExit.status).notin_(["COMPLETED", "CANCELLED"]),
    )
    phys_rows = (
        await session.execute(
            select(
                Asset.id,
                Asset.tag,
                Asset.name,
                Asset.category,
                Employee.employee_id.label("emp_code"),
                Employee.first_name,
                Employee.last_name,
                Employee.department,
                Employee.employment_status,
            )
            .select_from(Asset)
            .join(Employee, Asset.employee_id == Employee.id)
            .where(
                and_(
                    *emp_filters,
                    Asset.company_id == ctx.company_id,
                    Asset.is_deleted == False,  # noqa: E712
                    func.lower(Asset.status) == "assigned",
                    or_(
                        func.upper(Employee.employment_status) == "NOTICE_PERIOD",
                        Employee.id.in_(active_exit_emp_ids_subq),
                    ),
                )
            )
            .order_by(Employee.first_name.asc(), Asset.tag.asc())
        )
    ).all()

    combined: list[dict[str, Any]] = []
    for row in ar_rows:
        e_name = f"{row.first_name or ''} {row.last_name or ''}".strip()
        combined.append({
            "source": "exit_checklist",
            "employee_id": row.emp_code,
            "employee_name": e_name,
            "department": row.department,
            "asset": row.asset_name,
            "tag": "-",
            "exit_status": row.exit_status,
            "last_working_date": row.last_working_date.isoformat() if row.last_working_date else None,
            "return_status": row.return_status,
        })

    for row in phys_rows:
        e_name = f"{row.first_name or ''} {row.last_name or ''}".strip()
        combined.append({
            "source": "assigned_inventory",
            "employee_id": row.emp_code,
            "employee_name": e_name,
            "department": row.department,
            "asset": f"{row.name} ({row.category})",
            "tag": row.tag,
            "exit_status": row.employment_status,
            "last_working_date": None,
            "return_status": "ASSIGNED_TO_EXITING_EMP",
        })

    total = len(combined)
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No pending asset returns found.", pagination=pagination)

    start = (p.page - 1) * p.limit
    page_items = combined[start : start + p.limit]
    table_rows = [
        [
            item["employee_id"],
            item["employee_name"],
            item["department"],
            item["asset"],
            item["tag"],
            item["last_working_date"] or "N/A",
            item["return_status"],
        ]
        for item in page_items
    ]

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} pending asset return item(s) across exiting / notice-period employees.",
        data={"pending_returns": page_items, "total": total},
        tables=[
            ToolTable(
                title="Pending Asset Returns",
                headers=["Employee ID", "Employee Name", "Department", "Asset", "Tag", "LWD", "Return Status"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(page_items),
    )


# ---------------------------------------------------------------------------
# 25 & 26. Documents helpers + tools (strict metadata only!)
# ---------------------------------------------------------------------------


async def _build_document_scope_filters(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    *,
    mine: bool = False,
    employee_id: Optional[str] = None,
    department: Optional[str] = None,
) -> tuple[Optional[list[Any]], Optional[str]]:
    """Build strict tenant + visibility filters for EmployeeDocument."""
    if ctx.is_super_admin or not ctx.company_id:
        return None, "Access denied: tenant context required."

    filters: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
        EmployeeDocument.is_deleted == False,  # noqa: E712
    ]

    is_privileged_docs = ctx.can_access_confidential_docs() or is_hr_or_exec(ctx)
    role = (ctx.operational_role or "").strip().lower()

    if mine:
        if not ctx.employee_id:
            return [], None
        filters.append(EmployeeDocument.employee_id == ctx.employee_id)
        if not is_privileged_docs:
            filters.append(func.upper(EmployeeDocument.visibility) != "HR_ONLY")
    elif is_privileged_docs:
        pass  # org scope across all visibilities
    elif role == "manager":
        team_ids = list(ctx.team_employee_ids or frozenset())
        doc_settings = (
            await session.execute(
                select(DocumentSettings).where(DocumentSettings.company_id == ctx.company_id)
            )
        ).scalar_one_or_none()
        mgr_can_view = bool(doc_settings.manager_can_view_documents) if doc_settings else False

        filters.append(func.upper(EmployeeDocument.visibility) != "HR_ONLY")
        if not mgr_can_view or not team_ids:
            if not ctx.employee_id:
                return [], None
            filters.append(EmployeeDocument.employee_id == ctx.employee_id)
        else:
            filters.append(EmployeeDocument.employee_id.in_(team_ids))
            # PRIVATE is strictly owner + HR; DEPARTMENT requires matching department
            vis_clauses = [
                EmployeeDocument.employee_id == ctx.employee_id,
                func.upper(EmployeeDocument.visibility).in_(["PUBLIC", "MANAGER_ONLY"]),
            ]
            if ctx.department_name:
                vis_clauses.append(
                    and_(
                        func.upper(EmployeeDocument.visibility) == "DEPARTMENT",
                        func.lower(func.trim(Employee.department)) == ctx.department_name.strip().lower(),
                    )
                )
            filters.append(or_(*vis_clauses))
    else:
        # Regular employee / IT admin / recruiter without confidential docs permission -> own docs only (non HR_ONLY)
        if employee_id and employee_id.strip().upper() != (ctx.employee_code or "").upper() and parse_uuid(employee_id) != ctx.employee_id:
            return None, "Access denied: You can only view your own document metadata."
        if not ctx.employee_id:
            return [], None
        filters.append(EmployeeDocument.employee_id == ctx.employee_id)
        filters.append(func.upper(EmployeeDocument.visibility) != "HR_ONLY")

    if employee_id and not mine:
        parsed = parse_uuid(employee_id)
        if parsed is not None:
            if not is_privileged_docs and role == "manager" and parsed not in (ctx.team_employee_ids or frozenset()):
                return None, "Access denied: Employee is outside your team."
            filters.append(Employee.id == parsed)
        else:
            filters.append(func.upper(Employee.employee_id) == employee_id.strip().upper())

    if department and department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Employee.department)) == department.strip().lower())

    return filters, None


async def documents_list_pending(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[DocumentsListPendingInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List pending/verification documents & missing doc summary (metadata only — never paths/numbers/OCR)."""
    module = "documents"
    tool_name = "documents.list_pending"
    p = validate_params(params, DocumentsListPendingInput)

    filters, err_msg = await _build_document_scope_filters(
        session, ctx, mine=p.mine, employee_id=p.employee_id, department=p.department
    )
    if err_msg is not None:
        return denied_output(ctx, module, tool_name, err_msg)
    if not filters:
        return empty_output(ctx, module, tool_name, "No employee profile linked to your account.")

    doc_filters = list(filters)
    if p.status and p.status.strip().lower() not in {"", "all"}:
        doc_filters.append(func.upper(EmployeeDocument.status) == p.status.strip().upper())
    if p.document_type and p.document_type.strip().lower() not in {"", "all"}:
        doc_filters.append(func.lower(EmployeeDocument.document_type).ilike(f"%{p.document_type.strip().lower()}%"))

    total = int(
        (
            await session.execute(
                select(func.count(EmployeeDocument.id))
                .select_from(EmployeeDocument)
                .join(Employee, EmployeeDocument.employee_id == Employee.id)
                .where(and_(*doc_filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)

    offset = (p.page - 1) * p.limit
    rows = (
        await session.execute(
            select(
                EmployeeDocument.id,
                EmployeeDocument.title,
                EmployeeDocument.document_type,
                EmployeeDocument.status,
                EmployeeDocument.visibility,
                EmployeeDocument.is_verified,
                EmployeeDocument.issue_date,
                EmployeeDocument.expiry_date,
                EmployeeDocument.created_at,
                DocumentCategory.name.label("category_name"),
                Employee.employee_id.label("emp_code"),
                Employee.first_name,
                Employee.last_name,
                Employee.department,
            )
            .select_from(EmployeeDocument)
            .join(Employee, EmployeeDocument.employee_id == Employee.id)
            .outerjoin(DocumentCategory, EmployeeDocument.category_id == DocumentCategory.id)
            .where(and_(*doc_filters))
            .order_by(EmployeeDocument.created_at.desc(), EmployeeDocument.id.asc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    doc_settings = (
        await session.execute(
            select(DocumentSettings).where(DocumentSettings.company_id == ctx.company_id)
        )
    ).scalar_one_or_none()

    missing_docs_employees: list[dict[str, Any]] = []
    if p.include_missing_mandatory and (ctx.can_access_confidential_docs() or is_hr_or_exec(ctx)):
        # Employees with zero active uploaded documents
        no_doc_rows = (
            await session.execute(
                select(
                    Employee.employee_id,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.department,
                )
                .select_from(Employee)
                .outerjoin(
                    EmployeeDocument,
                    and_(
                        EmployeeDocument.employee_id == Employee.id,
                        EmployeeDocument.is_deleted == False,  # noqa: E712
                    ),
                )
                .where(
                    Employee.company_id == ctx.company_id,
                    Employee.is_deleted == False,  # noqa: E712
                    func.upper(Employee.status) == "ACTIVE",
                )
                .group_by(Employee.id, Employee.employee_id, Employee.first_name, Employee.last_name, Employee.department)
                .having(func.count(EmployeeDocument.id) == 0)
                .limit(20)
            )
        ).all()
        missing_docs_employees = [
            {
                "employee_id": r.employee_id,
                "employee_name": f"{r.first_name or ''} {r.last_name or ''}".strip(),
                "department": r.department,
            }
            for r in no_doc_rows
        ]

    if total == 0 and not missing_docs_employees:
        return empty_output(ctx, module, tool_name, "No matching employee documents found.", pagination=pagination)

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for r in rows:
        e_name = f"{r.first_name or ''} {r.last_name or ''}".strip()
        doc_label = r.title or r.category_name or r.document_type or "Document"
        items.append({
            "id": str(r.id),
            "employee_id": r.emp_code,
            "employee_name": e_name,
            "department": r.department,
            "title": doc_label,
            "document_type": r.document_type or r.category_name,
            "status": r.status,
            "visibility": r.visibility,
            "is_verified": bool(r.is_verified),
            "expiry_date": r.expiry_date.isoformat() if r.expiry_date else None,
            "uploaded_date": r.created_at.date().isoformat() if r.created_at else None,
        })
        table_rows.append([
            r.emp_code,
            e_name,
            r.department,
            doc_label,
            r.document_type or r.category_name or "-",
            r.status,
            r.expiry_date.isoformat() if r.expiry_date else "-",
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        (
            f"Found {total} document(s) (status: {p.status or 'ALL'})"
            + (f" and {len(missing_docs_employees)} active employee(s) with no uploaded documents." if missing_docs_employees else ".")
        ),
        data={
            "documents": items,
            "missing_documents_employees": missing_docs_employees,
            "require_document_verification": bool(doc_settings.require_document_verification) if doc_settings else True,
            "total": total,
        },
        tables=[
            ToolTable(
                title="Employee Documents (Metadata)",
                headers=["Employee ID", "Employee Name", "Department", "Document", "Type", "Status", "Expiry Date"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


async def documents_list_expiring(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[DocumentsListExpiringInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List expiring or expired employee documents within N days (strict metadata only)."""
    module = "documents"
    tool_name = "documents.list_expiring"
    p = validate_params(params, DocumentsListExpiringInput)

    filters, err_msg = await _build_document_scope_filters(session, ctx, department=p.department)
    if err_msg is not None:
        return denied_output(ctx, module, tool_name, err_msg)
    if not filters:
        return empty_output(ctx, module, tool_name, "No employee profile linked to your account.")

    today = company_today(ctx)
    cutoff = today + timedelta(days=p.within_days)
    exp_filters = list(filters) + [
        EmployeeDocument.status != "REJECTED",
        EmployeeDocument.expiry_date.isnot(None),
        EmployeeDocument.expiry_date <= cutoff,
    ]
    if not p.include_already_expired:
        exp_filters.append(EmployeeDocument.expiry_date >= today)

    total = int(
        (
            await session.execute(
                select(func.count(EmployeeDocument.id))
                .select_from(EmployeeDocument)
                .join(Employee, EmployeeDocument.employee_id == Employee.id)
                .where(and_(*exp_filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            f"No documents expiring within {p.within_days} day(s).",
            pagination=pagination,
        )

    offset = (p.page - 1) * p.limit
    rows = (
        await session.execute(
            select(
                EmployeeDocument.id,
                EmployeeDocument.title,
                EmployeeDocument.document_type,
                EmployeeDocument.status,
                EmployeeDocument.visibility,
                EmployeeDocument.expiry_date,
                DocumentCategory.name.label("category_name"),
                Employee.employee_id.label("emp_code"),
                Employee.first_name,
                Employee.last_name,
                Employee.department,
            )
            .select_from(EmployeeDocument)
            .join(Employee, EmployeeDocument.employee_id == Employee.id)
            .outerjoin(DocumentCategory, EmployeeDocument.category_id == DocumentCategory.id)
            .where(and_(*exp_filters))
            .order_by(EmployeeDocument.expiry_date.asc(), EmployeeDocument.id.asc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for r in rows:
        e_name = f"{r.first_name or ''} {r.last_name or ''}".strip()
        days_rem = (r.expiry_date - today).days if r.expiry_date else None
        doc_label = r.title or r.category_name or r.document_type or "Document"
        items.append({
            "id": str(r.id),
            "employee_id": r.emp_code,
            "employee_name": e_name,
            "department": r.department,
            "title": doc_label,
            "document_type": r.document_type or r.category_name,
            "status": r.status,
            "expiry_date": r.expiry_date.isoformat() if r.expiry_date else None,
            "days_remaining": days_rem,
            "is_expired": bool(days_rem is not None and days_rem < 0),
        })
        table_rows.append([
            r.emp_code,
            e_name,
            r.department,
            doc_label,
            r.expiry_date.isoformat() if r.expiry_date else "-",
            days_rem if days_rem is not None else "-",
            "Expired" if (days_rem is not None and days_rem < 0) else "Expiring Soon",
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} document(s) expired or expiring within {p.within_days} day(s).",
        data={"documents": items, "within_days": p.within_days, "total": total},
        tables=[
            ToolTable(
                title=f"Expiring Documents (within {p.within_days} days)",
                headers=["Employee ID", "Employee Name", "Department", "Document", "Expiry Date", "Days Remaining", "State"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 27. resignation.list_active
# ---------------------------------------------------------------------------


async def resignation_list_active(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[ResignationListActiveInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List active (and optionally withdrawn) employee resignations separated by approval stage."""
    module = "exit"
    tool_name = "resignation.list_active"
    p = validate_params(params, ResignationListActiveInput)

    scope, visible_ids = resolve_hr_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    base_filters: list[Any] = [
        EmployeeExit.company_id == ctx.company_id,
        EmployeeExit.is_deleted == False,  # noqa: E712
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
        func.lower(EmployeeExit.exit_type) == "resignation",
    ]
    if scope in ("team", "self"):
        id_list = list(visible_ids or frozenset())
        if not id_list:
            return empty_output(ctx, module, tool_name, "No employees found in your scope.")
        base_filters.append(EmployeeExit.employee_id.in_(id_list))
    if p.department and p.department.strip().lower() not in {"", "all"}:
        base_filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    stage_rows = (
        await session.execute(
            select(EmployeeExit.status, func.count(EmployeeExit.id))
            .select_from(EmployeeExit)
            .join(Employee, EmployeeExit.employee_id == Employee.id)
            .where(and_(*base_filters))
            .group_by(EmployeeExit.status)
        )
    ).all()
    stage_counts = {str(st or "UNKNOWN").upper(): int(cnt or 0) for st, cnt in stage_rows}

    list_filters = list(base_filters)
    if p.status and p.status.strip().lower() not in {"", "all"}:
        st_up = p.status.strip().upper()
        if st_up == "ACTIVE":
            list_filters.append(func.upper(EmployeeExit.status).notin_(["COMPLETED", "CANCELLED"]))
        else:
            list_filters.append(func.upper(EmployeeExit.status) == st_up)
    elif not p.include_withdrawn:
        list_filters.append(func.upper(EmployeeExit.status).notin_(["COMPLETED", "CANCELLED"]))

    total = int(
        (
            await session.execute(
                select(func.count(EmployeeExit.id))
                .select_from(EmployeeExit)
                .join(Employee, EmployeeExit.employee_id == Employee.id)
                .where(and_(*list_filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            "No matching resignation requests found.",
            data={"stage_counts": stage_counts},
            pagination=pagination,
        )

    offset = (p.page - 1) * p.limit
    rows = (
        await session.execute(
            select(
                EmployeeExit.id,
                EmployeeExit.status,
                EmployeeExit.last_working_date,
                EmployeeExit.notice_period_days_required,
                EmployeeExit.created_at,
                Employee.employee_id.label("emp_code"),
                Employee.first_name,
                Employee.last_name,
                Employee.department,
                Employee.designation,
            )
            .select_from(EmployeeExit)
            .join(Employee, EmployeeExit.employee_id == Employee.id)
            .where(and_(*list_filters))
            .order_by(EmployeeExit.last_working_date.asc(), EmployeeExit.created_at.desc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for r in rows:
        name = f"{r.first_name or ''} {r.last_name or ''}".strip()
        lwd_str = r.last_working_date.isoformat() if r.last_working_date else None
        items.append({
            "exit_id": str(r.id),
            "employee_id": r.emp_code,
            "employee_name": name,
            "department": r.department,
            "designation": r.designation,
            "status": r.status,
            "last_working_date": lwd_str,
            "notice_period_days": r.notice_period_days_required,
            "submitted_at": r.created_at.date().isoformat() if r.created_at else None,
        })
        table_rows.append([r.emp_code, name, r.department, r.designation, r.status, lwd_str or "N/A"])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} resignation record(s) (showing {len(items)} on page {p.page}).",
        data={
            "resignations": items,
            "stage_counts": stage_counts,
            "pending_manager_approval": stage_counts.get("PENDING_MANAGER_APPROVAL", 0),
            "pending_hr_approval": stage_counts.get("PENDING_HR_APPROVAL", 0),
            "hr_approved": stage_counts.get("HR_APPROVED", 0),
            "withdrawn_cancelled": stage_counts.get("CANCELLED", 0),
            "total": total,
        },
        tables=[
            ToolTable(
                title="Resignations",
                headers=["Employee ID", "Employee Name", "Department", "Designation", "Status", "Last Working Date"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 28. notice_period.list_active
# ---------------------------------------------------------------------------


async def notice_period_list_active(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[NoticePeriodListActiveInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List employees currently serving notice period and compute days remaining to last working date."""
    module = "exit"
    tool_name = "notice_period.list_active"
    p = validate_params(params, NoticePeriodListActiveInput)

    scope, visible_ids = resolve_hr_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    today = company_today(ctx)
    filters: list[Any] = [
        EmployeeExit.company_id == ctx.company_id,
        EmployeeExit.is_deleted == False,  # noqa: E712
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
        func.upper(EmployeeExit.status).notin_(["COMPLETED", "CANCELLED"]),
        or_(
            func.upper(EmployeeExit.status) == "NOTICE_PERIOD",
            func.upper(Employee.employment_status) == "NOTICE_PERIOD",
        ),
    ]
    if scope in ("team", "self"):
        id_list = list(visible_ids or frozenset())
        if not id_list:
            return empty_output(ctx, module, tool_name, "No employees found in your scope.")
        filters.append(EmployeeExit.employee_id.in_(id_list))
    if p.department and p.department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())
    if p.ending_within_days is not None:
        cutoff = today + timedelta(days=p.ending_within_days)
        filters.append(EmployeeExit.last_working_date <= cutoff)

    total = int(
        (
            await session.execute(
                select(func.count(EmployeeExit.id))
                .select_from(EmployeeExit)
                .join(Employee, EmployeeExit.employee_id == Employee.id)
                .where(and_(*filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No employees are currently serving notice period.", pagination=pagination)

    offset = (p.page - 1) * p.limit
    rows = (
        await session.execute(
            select(
                EmployeeExit.id,
                EmployeeExit.exit_type,
                EmployeeExit.status,
                EmployeeExit.last_working_date,
                EmployeeExit.notice_period_days_required,
                Employee.employee_id.label("emp_code"),
                Employee.first_name,
                Employee.last_name,
                Employee.department,
                Employee.designation,
                Employee.employment_status,
            )
            .select_from(EmployeeExit)
            .join(Employee, EmployeeExit.employee_id == Employee.id)
            .where(and_(*filters))
            .order_by(EmployeeExit.last_working_date.asc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for r in rows:
        name = f"{r.first_name or ''} {r.last_name or ''}".strip()
        days_rem = (r.last_working_date - today).days if r.last_working_date else None
        lwd_str = r.last_working_date.isoformat() if r.last_working_date else None
        items.append({
            "exit_id": str(r.id),
            "employee_id": r.emp_code,
            "employee_name": name,
            "department": r.department,
            "designation": r.designation,
            "exit_type": r.exit_type,
            "exit_status": r.status,
            "employment_status": r.employment_status,
            "last_working_date": lwd_str,
            "days_remaining": days_rem,
        })
        table_rows.append([
            r.emp_code,
            name,
            r.department,
            r.designation,
            lwd_str or "N/A",
            days_rem if days_rem is not None else "-",
            r.status,
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} employee(s) in active notice period (as of {today.isoformat()}).",
        data={"as_of_date": today.isoformat(), "notice_period_employees": items, "total": total},
        tables=[
            ToolTable(
                title="Employees in Notice Period",
                headers=["Employee ID", "Employee Name", "Department", "Designation", "Last Working Date", "Days Remaining", "Exit Status"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 29. termination.list_in_progress
# ---------------------------------------------------------------------------


async def termination_list_in_progress(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[TerminationListInProgressInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List involuntary exits (termination, layoff, probation_failure), strictly gated."""
    module = "exit"
    tool_name = "termination.list_in_progress"
    p = validate_params(params, TerminationListInProgressInput)

    if ctx.is_super_admin or not ctx.company_id or not ctx.can_access_terminations():
        return denied_output(
            ctx,
            module,
            tool_name,
            "Access denied: Viewing involuntary terminations/layoffs requires termination authorization.",
        )

    in_progress_statuses = {
        "SUBMITTED",
        "PENDING_MANAGER_APPROVAL",
        "PENDING_HR_APPROVAL",
        "HR_APPROVED",
        "NOTICE_PERIOD",
        "KNOWLEDGE_TRANSFER_PENDING",
        "ASSET_RETURN_PENDING",
        "NO_DUES_PENDING",
        "EXIT_INTERVIEW_PENDING",
        "FNF_PENDING",
        "FNF_FINALIZED",
    }
    completed_statuses = {"SETTLED", "COMPLETED"}

    base_filters: list[Any] = [
        EmployeeExit.company_id == ctx.company_id,
        EmployeeExit.is_deleted == False,  # noqa: E712
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
        func.lower(EmployeeExit.exit_type).in_(_TERMINATION_TYPES),
    ]
    if p.exit_type and p.exit_type.strip().lower() not in {"", "all"}:
        base_filters.append(func.lower(EmployeeExit.exit_type) == p.exit_type.strip().lower())
    if p.department and p.department.strip().lower() not in {"", "all"}:
        base_filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    status_counts_rows = (
        await session.execute(
            select(EmployeeExit.status, func.count(EmployeeExit.id))
            .select_from(EmployeeExit)
            .join(Employee, EmployeeExit.employee_id == Employee.id)
            .where(and_(*base_filters))
            .group_by(EmployeeExit.status)
        )
    ).all()
    in_progress_count = 0
    completed_count = 0
    for st, cnt in status_counts_rows:
        st_up = str(st or "").upper()
        c = int(cnt or 0)
        if st_up in completed_statuses:
            completed_count += c
        elif st_up != "CANCELLED":
            in_progress_count += c

    list_filters = list(base_filters)
    req_st = (p.status or "in_progress").strip().lower()
    if req_st == "in_progress":
        list_filters.append(func.upper(EmployeeExit.status).in_(list(in_progress_statuses)))
    elif req_st == "completed":
        list_filters.append(func.upper(EmployeeExit.status).in_(list(completed_statuses)))
    elif req_st != "all":
        list_filters.append(func.upper(EmployeeExit.status) == req_st.upper())

    total = int(
        (
            await session.execute(
                select(func.count(EmployeeExit.id))
                .select_from(EmployeeExit)
                .join(Employee, EmployeeExit.employee_id == Employee.id)
                .where(and_(*list_filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(
            ctx,
            module,
            tool_name,
            "No matching termination/layoff records found.",
            data={"in_progress_count": in_progress_count, "completed_count": completed_count},
            pagination=pagination,
        )

    offset = (p.page - 1) * p.limit
    rows = (
        await session.execute(
            select(
                EmployeeExit.id,
                EmployeeExit.exit_type,
                EmployeeExit.status,
                EmployeeExit.effective_date,
                EmployeeExit.last_working_date,
                Employee.employee_id.label("emp_code"),
                Employee.first_name,
                Employee.last_name,
                Employee.department,
                Employee.designation,
            )
            .select_from(EmployeeExit)
            .join(Employee, EmployeeExit.employee_id == Employee.id)
            .where(and_(*list_filters))
            .order_by(EmployeeExit.last_working_date.desc(), EmployeeExit.created_at.desc())
            .limit(p.limit)
            .offset(offset)
        )
    ).all()

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for r in rows:
        name = f"{r.first_name or ''} {r.last_name or ''}".strip()
        eff_str = r.effective_date.isoformat() if r.effective_date else None
        lwd_str = r.last_working_date.isoformat() if r.last_working_date else None
        items.append({
            "exit_id": str(r.id),
            "employee_id": r.emp_code,
            "employee_name": name,
            "department": r.department,
            "designation": r.designation,
            "exit_type": r.exit_type,
            "status": r.status,
            "effective_date": eff_str,
            "last_working_date": lwd_str,
        })
        table_rows.append([r.emp_code, name, r.department, r.exit_type, r.status, eff_str or lwd_str or "N/A"])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Terminations summary: {in_progress_count} in progress, {completed_count} completed.",
        data={
            "in_progress_count": in_progress_count,
            "completed_count": completed_count,
            "terminations": items,
            "total": total,
        },
        tables=[
            ToolTable(
                title="Involuntary Exits (Terminations / Layoffs)",
                headers=["Employee ID", "Employee Name", "Department", "Exit Type", "Status", "Effective / LWD"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 30. offboarding.list_pending
# ---------------------------------------------------------------------------


async def offboarding_list_pending(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[OffboardingListPendingInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List pending offboarding workflows with KT, asset return, clearance, interview & FnF statuses."""
    module = "exit"
    tool_name = "offboarding.list_pending"
    p = validate_params(params, OffboardingListPendingInput)

    scope, visible_ids = resolve_hr_scope(ctx)
    if scope == "none" or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    filters: list[Any] = [
        EmployeeExit.company_id == ctx.company_id,
        EmployeeExit.is_deleted == False,  # noqa: E712
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
        func.upper(EmployeeExit.status).in_(_OFFBOARDING_STATUSES),
    ]
    if scope in ("team", "self"):
        id_list = list(visible_ids or frozenset())
        if not id_list:
            return empty_output(ctx, module, tool_name, "No employees found in your scope.")
        filters.append(EmployeeExit.employee_id.in_(id_list))
    if p.stage and p.stage.strip().lower() not in {"", "all"}:
        filters.append(func.upper(EmployeeExit.status) == p.stage.strip().upper())
    if p.department and p.department.strip().lower() not in {"", "all"}:
        filters.append(func.lower(func.trim(Employee.department)) == p.department.strip().lower())

    total = int(
        (
            await session.execute(
                select(func.count(EmployeeExit.id))
                .select_from(EmployeeExit)
                .join(Employee, EmployeeExit.employee_id == Employee.id)
                .where(and_(*filters))
            )
        ).scalar()
        or 0
    )
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No pending offboarding workflows found.", pagination=pagination)

    offset = (p.page - 1) * p.limit
    exits = list(
        (
            await session.execute(
                select(EmployeeExit)
                .join(Employee, EmployeeExit.employee_id == Employee.id)
                .options(
                    selectinload(EmployeeExit.employee).load_only(*SAFE_EMPLOYEE_COLUMNS),
                    selectinload(EmployeeExit.knowledge_transfers),
                    selectinload(EmployeeExit.asset_returns),
                    selectinload(EmployeeExit.departmental_clearances),
                    selectinload(EmployeeExit.clearances),
                    selectinload(EmployeeExit.exit_interviews),
                    selectinload(EmployeeExit.fnf_settlements),
                )
                .where(and_(*filters))
                .order_by(EmployeeExit.last_working_date.asc(), EmployeeExit.created_at.desc())
                .limit(p.limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    can_see_fnf_money = ctx.can_access_individual_salaries()
    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    for ex in exits:
        emp = ex.employee
        e_name = emp_full_name(emp) if emp else "Employee"
        e_code = emp.employee_id if emp else "-"
        dept = emp.department if emp else "-"

        kt_pending = (
            any(not kt.is_completed for kt in ex.knowledge_transfers)
            if ex.knowledge_transfers
            else ex.status == "KNOWLEDGE_TRANSFER_PENDING"
        )
        asset_pending_count = sum(
            1 for ar in ex.asset_returns if (ar.return_status or "").upper() == "PENDING"
        )
        pending_depts = [
            dc.department
            for dc in ex.departmental_clearances
            if (dc.status or "").upper() == "PENDING"
        ]
        if not ex.departmental_clearances and ex.clearances:
            clr = ex.clearances[0]
            for label, cleared in (
                ("IT", clr.it_clearance),
                ("HR", clr.hr_clearance),
                ("FINANCE", clr.finance_clearance),
                ("ADMIN", clr.admin_clearance),
                ("MANAGER", clr.manager_clearance),
                ("SECURITY", clr.security_clearance),
            ):
                if not cleared:
                    pending_depts.append(label)

        interview_pending = len(ex.exit_interviews) == 0
        fnf_obj = ex.fnf_settlements[0] if ex.fnf_settlements else None
        fnf_state = fnf_obj.payment_status if fnf_obj else ex.fnf_status

        item: dict[str, Any] = {
            "exit_id": str(ex.id),
            "employee_id": e_code,
            "employee_name": e_name,
            "department": dept,
            "exit_type": ex.exit_type,
            "stage": ex.status,
            "last_working_date": ex.last_working_date.isoformat() if ex.last_working_date else None,
            "kt_pending": kt_pending,
            "pending_asset_returns": asset_pending_count,
            "pending_clearances": pending_depts,
            "exit_interview_pending": interview_pending,
            "fnf_status": fnf_state,
        }
        if can_see_fnf_money and fnf_obj is not None:
            item["fnf_net_payable"] = round(float(fnf_obj.net_payable_amount or 0), 2)

        items.append(item)
        table_rows.append([
            e_code,
            e_name,
            dept,
            ex.status,
            ex.last_working_date.isoformat() if ex.last_working_date else "N/A",
            "Pending" if kt_pending else "Done",
            asset_pending_count,
            ", ".join(pending_depts) if pending_depts else "Cleared",
            "Pending" if interview_pending else "Done",
            fnf_state,
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} pending offboarding workflow(s) (showing {len(items)} on page {p.page}).",
        data={"offboarding": items, "total": total},
        tables=[
            ToolTable(
                title="Pending Offboarding Workflows",
                headers=[
                    "Employee ID",
                    "Employee Name",
                    "Department",
                    "Stage",
                    "LWD",
                    "KT",
                    "Pending Assets",
                    "Pending Clearances",
                    "Exit Interview",
                    "FnF Status",
                ],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 31. support.list_tickets
# ---------------------------------------------------------------------------


async def support_list_tickets(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[SupportListTicketsInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """List helpdesk tickets scoped by caller's ticket visibility and dynamic SLA evaluation."""
    module = "support"
    tool_name = "support.list_tickets"
    p = validate_params(params, SupportListTicketsInput)

    if ctx.is_super_admin or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    ticket_scope = (ctx.can_access_tickets_scope() or "self").strip().lower()
    if ticket_scope == "none":
        return denied_output(ctx, module, tool_name, "Access denied: Helpdesk access is not permitted.")

    filters: list[Any] = [HelpdeskTicket.company_id == ctx.company_id]
    if ticket_scope == "it":
        filters.append(
            or_(
                func.upper(HelpdeskTicket.category) == "IT",
                HelpdeskTicket.requester_id == ctx.user_id,
                HelpdeskTicket.assigned_to_id == ctx.user_id,
            )
        )
    elif ticket_scope == "team":
        team_user_ids: list[uuid.UUID] = [ctx.user_id]
        if ctx.team_employee_ids:
            u_rows = (
                await session.execute(
                    select(Employee.user_id).where(
                        Employee.company_id == ctx.company_id,
                        Employee.id.in_(list(ctx.team_employee_ids)),
                        Employee.user_id.isnot(None),
                    )
                )
            ).scalars().all()
            team_user_ids.extend([u for u in u_rows if u is not None])
        filters.append(
            or_(
                HelpdeskTicket.requester_id.in_(team_user_ids),
                HelpdeskTicket.assigned_to_id.in_(team_user_ids),
            )
        )
    elif ticket_scope != "org":
        filters.append(
            or_(
                HelpdeskTicket.requester_id == ctx.user_id,
                HelpdeskTicket.assigned_to_id == ctx.user_id,
            )
        )

    if p.status and p.status.strip().lower() not in {"", "all"}:
        filters.append(func.lower(HelpdeskTicket.status) == p.status.strip().lower())
    if p.priority and p.priority.strip().lower() not in {"", "all"}:
        filters.append(func.lower(HelpdeskTicket.priority) == p.priority.strip().lower())
    if p.category and p.category.strip().lower() not in {"", "all"}:
        filters.append(func.lower(HelpdeskTicket.category) == p.category.strip().lower())
    if p.assigned_to_me:
        filters.append(HelpdeskTicket.assigned_to_id == ctx.user_id)
    if p.search and p.search.strip():
        pat = f"%{p.search.strip()}%"
        filters.append(
            or_(
                HelpdeskTicket.ticket_number.ilike(pat),
                HelpdeskTicket.subject.ilike(pat),
                HelpdeskTicket.category.ilike(pat),
            )
        )

    # Fetch bounded set so dynamic SLA breach checks remain accurate without N+1
    stmt = (
        select(HelpdeskTicket)
        .where(and_(*filters))
        .order_by(HelpdeskTicket.created_at.desc(), HelpdeskTicket.id.asc())
        .limit(500)
    )
    tickets = list((await session.execute(stmt)).scalars().all())

    evaluated: list[tuple[HelpdeskTicket, bool]] = []
    for t in tickets:
        breached = HelpdeskSLAService.check_is_breached(
            status=t.status,
            sla_resolution_due_at=t.sla_resolution_due_at,
            sla_first_response_due_at=t.sla_first_response_due_at,
            first_responded_at=t.first_responded_at,
            resolved_at=t.resolved_at,
        )
        if p.sla_breached is not None and breached != p.sla_breached:
            continue
        evaluated.append((t, breached))

    total = len(evaluated)
    pagination = build_pagination(p.page, p.limit, total)
    if total == 0:
        return empty_output(ctx, module, tool_name, "No support tickets matched your criteria.", pagination=pagination)

    start = (p.page - 1) * p.limit
    page_pairs = evaluated[start : start + p.limit]

    user_ids = {t.requester_id for t, _ in page_pairs} | {
        t.assigned_to_id for t, _ in page_pairs if t.assigned_to_id is not None
    }
    user_map: dict[uuid.UUID, str] = {}
    if user_ids:
        u_rows = (
            await session.execute(
                select(User.id, User.name).where(User.id.in_(list(user_ids)))
            )
        ).all()
        user_map = {uid: uname for uid, uname in u_rows}

    items: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    breached_total = sum(1 for _, b in evaluated if b)
    for t, breached in page_pairs:
        req_name = user_map.get(t.requester_id, "User")
        asn_name = user_map.get(t.assigned_to_id, "Unassigned") if t.assigned_to_id else "Unassigned"
        items.append({
            "ticket_number": t.ticket_number,
            "subject": t.subject,
            "category": t.category,
            "priority": t.priority,
            "status": t.status,
            "requester": req_name,
            "assigned_to": asn_name,
            "sla_breached": breached,
            "created_at": t.created_at.date().isoformat() if t.created_at else None,
        })
        table_rows.append([
            t.ticket_number,
            t.subject,
            t.category,
            t.priority,
            t.status,
            asn_name,
            "Yes" if breached else "No",
        ])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Found {total} support ticket(s) ({breached_total} SLA breached; showing {len(items)} on page {p.page}).",
        data={"tickets": items, "sla_breached_count": breached_total, "scope": ticket_scope, "total": total},
        tables=[
            ToolTable(
                title="Helpdesk Tickets",
                headers=["Ticket #", "Subject", "Category", "Priority", "Status", "Assigned To", "SLA Breached"],
                rows=table_rows,
                total=total,
            )
        ],
        pagination=pagination,
        result_count=len(items),
    )


# ---------------------------------------------------------------------------
# 32. organization.get_settings
# ---------------------------------------------------------------------------


async def organization_get_settings(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[OrganizationGetSettingsInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Return non-secret organization settings, holidays, shifts, and matching published policies."""
    module = "organization"
    tool_name = "organization.get_settings"
    p = validate_params(params, OrganizationGetSettingsInput)

    if ctx.is_super_admin or not ctx.company_id:
        return denied_output(ctx, module, tool_name, "Access denied: tenant context required.")

    topic = (p.topic or "general").strip().lower()
    can_org_settings = ctx.can_access_org_settings()
    can_payroll = ctx.can_access_payroll_org() or can_org_settings

    if topic == "payroll" and not can_payroll:
        return denied_output(
            ctx, module, tool_name, "Access denied: Payroll configuration settings require payroll or admin privileges."
        )
    if topic == "security" and not can_org_settings:
        return denied_output(
            ctx, module, tool_name, "Access denied: Security policy settings require organization admin privileges."
        )

    company = (
        await session.execute(select(Company).where(Company.id == ctx.company_id))
    ).scalar_one_or_none()
    comp_settings = (
        await session.execute(select(CompanySettings).where(CompanySettings.company_id == ctx.company_id))
    ).scalar_one_or_none()
    leave_settings = (
        await session.execute(select(LeaveSettings).where(LeaveSettings.company_id == ctx.company_id))
    ).scalar_one_or_none()

    shifts = list(
        (
            await session.execute(
                select(Shift).where(
                    Shift.company_id == ctx.company_id,
                    Shift.deleted_at.is_(None),
                    Shift.is_active == True,  # noqa: E712
                )
            )
        )
        .scalars()
        .all()
    )

    today = company_today(ctx)
    end_horizon = today + timedelta(days=90)
    h_rows = (
        await session.execute(
            select(Holiday.name, Holiday.holiday_date, Holiday.type)
            .where(
                Holiday.company_id == ctx.company_id,
                Holiday.holiday_date >= today,
                Holiday.holiday_date <= end_horizon,
            )
            .order_by(Holiday.holiday_date.asc())
            .limit(20)
        )
    ).all()
    hc_rows = (
        await session.execute(
            select(HolidayCalendar.holiday_name, HolidayCalendar.holiday_date, HolidayCalendar.holiday_type)
            .where(
                HolidayCalendar.company_id == ctx.company_id,
                HolidayCalendar.is_archived == False,  # noqa: E712
                HolidayCalendar.is_optional == False,  # noqa: E712
                HolidayCalendar.holiday_date >= today,
                HolidayCalendar.holiday_date <= end_horizon,
            )
            .order_by(HolidayCalendar.holiday_date.asc())
            .limit(20)
        )
    ).all()

    seen_holidays: set[tuple[str, str]] = set()
    holidays: list[dict[str, Any]] = []
    for h_name, h_date, h_type in list(h_rows) + list(hc_rows):
        key = (h_date.isoformat(), str(h_name).strip().lower())
        if key not in seen_holidays:
            seen_holidays.add(key)
            holidays.append({"name": h_name, "date": h_date.isoformat(), "type": h_type})
    holidays.sort(key=lambda h: h["date"])

    settings_data: dict[str, Any] = {
        "company": {
            "name": company.name if company else ctx.company_name,
            "timezone": (comp_settings.timezone if comp_settings else None) or (company.timezone if company else ctx.company_timezone),
            "currency": (comp_settings.currency if comp_settings else None) or (company.currency if company else "INR"),
            "status": company.status if company else None,
        },
        "work_schedule": {
            "working_days": comp_settings.working_days if comp_settings else ["Mon", "Tue", "Wed", "Thu", "Fri"],
            "office_start_time": comp_settings.office_start_time if comp_settings else None,
            "office_end_time": comp_settings.office_end_time if comp_settings else None,
            "week_start_day": comp_settings.week_start_day if comp_settings else None,
            "financial_year": comp_settings.financial_year if comp_settings else None,
        },
        "shifts": [
            {
                "code": s.code,
                "name": s.name,
                "start_time": s.start_time.strftime("%H:%M") if s.start_time else None,
                "end_time": s.end_time.strftime("%H:%M") if s.end_time else None,
                "working_days": s.working_days,
                "grace_period_minutes": s.grace_period_minutes,
                "is_default": s.is_default,
            }
            for s in shifts
        ],
        "upcoming_holidays": holidays,
    }

    if leave_settings:
        settings_data["leave_settings"] = {
            "leave_year_start_month": leave_settings.leave_year_start_month,
            "allow_half_day_leave": leave_settings.allow_half_day_leave,
            "allow_negative_balance": leave_settings.allow_negative_balance,
            "require_manager_approval": leave_settings.require_manager_approval,
            "max_consecutive_leave_days": leave_settings.max_consecutive_leave_days,
            "carry_forward_enabled": leave_settings.carry_forward_enabled,
            "carry_forward_limit": leave_settings.carry_forward_limit,
            "leave_encashment_enabled": leave_settings.leave_encashment_enabled,
        }

    if can_payroll:
        pay_cfg = (
            await session.execute(
                select(StatutoryComplianceConfig).where(
                    StatutoryComplianceConfig.company_id == ctx.company_id,
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                )
            )
        ).scalars().first()
        if pay_cfg:
            # Non-secret payroll configuration ONLY (never bank_name/ifsc/PAN/GST/TAN/CIN)
            settings_data["payroll_settings"] = {
                "pay_cycle_type": pay_cfg.pay_cycle_type,
                "cutoff_date": pay_cfg.cutoff_date,
                "salary_payment_date": pay_cfg.salary_payment_date,
                "working_days_policy": pay_cfg.working_days_policy,
                "lop_basis": pay_cfg.lop_basis,
                "default_tax_regime": pay_cfg.default_tax_regime,
                "pf_enabled": pay_cfg.pf_enabled,
                "esi_enabled": pay_cfg.esi_enabled,
                "overtime_enabled": pay_cfg.overtime_enabled,
                "auto_email_payslips": pay_cfg.auto_email_payslips,
            }

    if can_org_settings:
        sec_pol = (
            await session.execute(select(SecurityPolicy).where(SecurityPolicy.company_id == ctx.company_id))
        ).scalar_one_or_none()
        if sec_pol:
            settings_data["security_policy"] = {
                "session_timeout_minutes": sec_pol.session_timeout_minutes,
                "idle_timeout_minutes": sec_pol.idle_timeout_minutes,
                "max_concurrent_sessions": sec_pol.max_concurrent_sessions,
                "min_password_length": sec_pol.min_password_length,
                "mfa_enabled": sec_pol.mfa_enabled,
                "mask_salary_non_payroll": sec_pol.mask_salary_non_payroll,
            }

    # Matching published CompanyPolicyDocument + CompanyPolicyChunk citations
    citations: list[ToolCitation] = []
    search_query = p.policy_query or (p.topic if p.topic and p.topic.lower() not in {"general", "all"} else "")
    if search_query:
        terms = tokenize_terms(search_query)
        chunk_stmt = (
            select(CompanyPolicyChunk)
            .join(CompanyPolicyChunk.document)
            .options(selectinload(CompanyPolicyChunk.document))
            .where(
                CompanyPolicyDocument.company_id == ctx.company_id,
                func.upper(CompanyPolicyDocument.status) == "PUBLISHED",
            )
            .order_by(CompanyPolicyDocument.created_at.desc(), CompanyPolicyChunk.chunk_order.asc())
            .limit(40)
        )
        chunks = list((await session.execute(chunk_stmt)).scalars().all())

        # Resolve caller employee for audience targeting check if non-admin
        caller_emp = None
        if not is_hr_or_exec(ctx) and ctx.employee_id:
            caller_emp = (
                await session.execute(
                    select(Employee)
                    .options(load_only(*SAFE_EMPLOYEE_COLUMNS))
                    .where(Employee.id == ctx.employee_id, Employee.company_id == ctx.company_id)
                )
            ).scalar_one_or_none()

        scored: list[tuple[float, CompanyPolicyDocument, CompanyPolicyChunk]] = []
        for chunk in chunks:
            doc = chunk.document
            if not doc:
                continue
            if not is_hr_or_exec(ctx):
                has_restrictions = any([
                    bool(doc.target_branch_ids),
                    bool(doc.target_departments),
                    bool(doc.target_roles),
                    bool(doc.target_employment_types),
                ])
                if has_restrictions:
                    if not caller_emp:
                        continue
                    if not PolicyGovernanceService.employee_matches(doc, caller_emp):
                        continue
            score = lexical_relevance(search_query, terms, chunk.chunk_text, doc.title, doc.category) if terms else 0.5
            if score >= 0.2:
                scored.append((score, doc, chunk))

        scored.sort(key=lambda x: x[0], reverse=True)
        for _, doc, chunk in scored[:5]:
            citations.append(
                ToolCitation(
                    document=doc.title,
                    section=doc.category or "General",
                    snippet=extract_policy_snippet(chunk.chunk_text, terms or [search_query]),
                    page=chunk.chunk_order + 1,
                )
            )

    table_rows = [
        ["Company", settings_data["company"]["name"] or "N/A"],
        ["Timezone", settings_data["company"]["timezone"]],
        ["Currency", settings_data["company"]["currency"]],
        ["Active Shifts", len(shifts)],
        ["Upcoming Holidays (90d)", len(holidays)],
        ["Matching Policy Citations", len(citations)],
    ]

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Organization settings for {settings_data['company']['name'] or 'your company'} ({settings_data['company']['timezone']}).",
        data=settings_data,
        tables=[ToolTable(title="Organization Configuration Summary", headers=["Setting", "Value"], rows=table_rows)],
        citations=citations,
        result_count=1,
    )


# ---------------------------------------------------------------------------
# 33a. analytics.workforce_summary
# ---------------------------------------------------------------------------


async def analytics_workforce_summary(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[AnalyticsWorkforceSummaryInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Return permission-aware HR operational snapshot across workforce, attendance, leaves, jobs, exits & support."""
    module = "analytics"
    tool_name = "analytics.workforce_summary"
    p = validate_params(params, AnalyticsWorkforceSummaryInput)

    dir_scope, dir_ids = resolve_directory_scope(ctx)
    hr_scope, hr_ids = resolve_hr_scope(ctx)
    role = (ctx.operational_role or "").strip().lower()

    if ctx.is_super_admin or not ctx.company_id or (dir_scope in ("none", "self") and hr_scope in ("none", "self")):
        return denied_output(
            ctx, module, tool_name, "Access denied: Workforce analytics require manager, IT/HR admin, or executive access."
        )

    dept_filter_val = p.department.strip().lower() if p.department and p.department.strip().lower() not in {"", "all"} else None
    emp_base: list[Any] = [
        Employee.company_id == ctx.company_id,
        Employee.is_deleted == False,  # noqa: E712
    ]
    if dir_scope == "team":
        if not dir_ids:
            return empty_output(ctx, module, tool_name, "No employees found in your scope.")
        emp_base.append(Employee.id.in_(list(dir_ids)))
    if dept_filter_val:
        emp_base.append(func.lower(func.trim(Employee.department)) == dept_filter_val)

    total_employees = int((await session.execute(select(func.count(Employee.id)).where(and_(*emp_base)))).scalar() or 0)
    active_employees = int(
        (
            await session.execute(
                select(func.count(Employee.id)).where(
                    and_(
                        *emp_base,
                        func.upper(Employee.status) == "ACTIVE",
                        func.upper(Employee.employment_status).notin_(["EXITED", "TERMINATED"]),
                    )
                )
            )
        ).scalar()
        or 0
    )

    dept_rows = (
        await session.execute(
            select(Employee.department, func.count(Employee.id))
            .where(and_(*emp_base, func.upper(Employee.status) == "ACTIVE"))
            .group_by(Employee.department)
            .order_by(func.count(Employee.id).desc())
            .limit(10)
        )
    ).all()
    dept_breakdown = [{"department": d or "Unassigned", "count": int(c or 0)} for d, c in dept_rows]

    summary_data: dict[str, Any] = {
        "scope": hr_scope if is_hr_or_exec(ctx) or role == "manager" else dir_scope,
        "total_employees": total_employees,
        "active_employees": active_employees,
        "department_breakdown": dept_breakdown,
    }
    table_rows: list[list[Any]] = [
        ["Total Employees", total_employees],
        ["Active Employees", active_employees],
    ]

    # Attendance & leaves & exits (HR / Executive / Manager)
    if is_hr_or_exec(ctx) or role == "manager":
        att_res = await evaluate_daily_attendance(
            session,
            ctx,
            target_date=p.target_date,
            department=p.department,
            scope=hr_scope,
            visible_ids=hr_ids,
        )
        summary_data["attendance_today"] = {k: v for k, v in att_res.items() if k != "records"}
        table_rows.extend([
            [f"Present ({att_res['date']})", att_res["present"]],
            [f"Absent ({att_res['date']})", att_res["absent"]],
            [f"On Leave ({att_res['date']})", att_res["on_leave"]],
            [f"Late Arrivals ({att_res['date']})", att_res["late"]],
        ])

        leave_filters = [
            *emp_base,
            func.upper(LeaveRequest.status) == "PENDING",
        ]
        pending_leaves = int(
            (
                await session.execute(
                    select(func.count(LeaveRequest.id))
                    .select_from(LeaveRequest)
                    .join(Employee, LeaveRequest.employee_id == Employee.id)
                    .where(and_(*leave_filters))
                )
            ).scalar()
            or 0
        )
        summary_data["pending_leave_requests"] = pending_leaves
        table_rows.append(["Pending Leave Requests", pending_leaves])

        exit_filters = [
            EmployeeExit.company_id == ctx.company_id,
            EmployeeExit.is_deleted == False,  # noqa: E712
            Employee.company_id == ctx.company_id,
            Employee.is_deleted == False,  # noqa: E712
            func.upper(EmployeeExit.status).notin_(["COMPLETED", "CANCELLED"]),
        ]
        if hr_scope == "team" and hr_ids:
            exit_filters.append(EmployeeExit.employee_id.in_(list(hr_ids)))
        if dept_filter_val:
            exit_filters.append(func.lower(func.trim(Employee.department)) == dept_filter_val)

        exit_counts = (
            await session.execute(
                select(
                    func.count(EmployeeExit.id).label("active_exits"),
                    func.coalesce(
                        func.sum(case((func.upper(EmployeeExit.status) == "NOTICE_PERIOD", 1), else_=0)), 0
                    ).label("in_notice"),
                )
                .select_from(EmployeeExit)
                .join(Employee, EmployeeExit.employee_id == Employee.id)
                .where(and_(*exit_filters))
            )
        ).one()
        summary_data["active_exits"] = int(exit_counts.active_exits or 0)
        summary_data["employees_in_notice_period"] = int(exit_counts.in_notice or 0)
        table_rows.append(["Active Exits", summary_data["active_exits"]])
        table_rows.append(["In Notice Period", summary_data["employees_in_notice_period"]])

    # Recruitment (only if permitted)
    if ctx.can_access_recruitment():
        job_filters: list[Any] = [
            Job.company_id == ctx.company_id,
            Job.is_deleted == False,  # noqa: E712
            func.upper(Job.status).in_(["OPEN", "ACTIVE", "PUBLISHED"]),
        ]
        if dept_filter_val:
            job_filters.append(func.lower(func.trim(Job.department)) == dept_filter_val)
        job_agg = (
            await session.execute(
                select(func.count(Job.id), func.coalesce(func.sum(Job.vacancies), 0)).where(and_(*job_filters))
            )
        ).one()
        summary_data["open_jobs"] = int(job_agg[0] or 0)
        summary_data["open_vacancies"] = int(job_agg[1] or 0)
        table_rows.append(["Open Jobs (Vacancies)", f"{summary_data['open_jobs']} ({summary_data['open_vacancies']})"])

    # Tickets (scoped)
    ticket_scope = (ctx.can_access_tickets_scope() or "none").strip().lower()
    if ticket_scope != "none":
        t_filters: list[Any] = [
            HelpdeskTicket.company_id == ctx.company_id,
            func.lower(HelpdeskTicket.status).in_(["open", "in progress", "reopened"]),
        ]
        if ticket_scope == "it":
            t_filters.append(
                or_(
                    func.upper(HelpdeskTicket.category) == "IT",
                    HelpdeskTicket.requester_id == ctx.user_id,
                    HelpdeskTicket.assigned_to_id == ctx.user_id,
                )
            )
        elif ticket_scope == "team" and ctx.team_employee_ids:
            u_ids = list(
                (
                    await session.execute(
                        select(Employee.user_id).where(
                            Employee.company_id == ctx.company_id,
                            Employee.id.in_(list(ctx.team_employee_ids)),
                            Employee.user_id.isnot(None),
                        )
                    )
                ).scalars().all()
            )
            u_ids.append(ctx.user_id)
            t_filters.append(or_(HelpdeskTicket.requester_id.in_(u_ids), HelpdeskTicket.assigned_to_id.in_(u_ids)))
        elif ticket_scope == "self":
            t_filters.append(or_(HelpdeskTicket.requester_id == ctx.user_id, HelpdeskTicket.assigned_to_id == ctx.user_id))
        open_tickets = int((await session.execute(select(func.count(HelpdeskTicket.id)).where(and_(*t_filters)))).scalar() or 0)
        summary_data["open_tickets"] = open_tickets
        table_rows.append(["Open Helpdesk Tickets", open_tickets])

    # Confidential docs verification pending (HR / Exec / doc-authorized only)
    if ctx.can_access_confidential_docs() or is_hr_or_exec(ctx):
        pending_docs = int(
            (
                await session.execute(
                    select(func.count(EmployeeDocument.id))
                    .select_from(EmployeeDocument)
                    .join(Employee, EmployeeDocument.employee_id == Employee.id)
                    .where(
                        Employee.company_id == ctx.company_id,
                        Employee.is_deleted == False,  # noqa: E712
                        EmployeeDocument.is_deleted == False,  # noqa: E712
                        func.upper(EmployeeDocument.status) == "PENDING",
                    )
                )
            ).scalar()
            or 0
        )
        summary_data["pending_document_verifications"] = pending_docs
        table_rows.append(["Pending Document Verifications", pending_docs])

    # Pending onboarding tasks (IT Admin sees IT tasks only)
    if is_hr_or_exec(ctx) or role in {"manager", "it_admin"}:
        onb_filters: list[Any] = [
            OnboardingTaskChecklist.company_id == ctx.company_id,
            Employee.company_id == ctx.company_id,
            Employee.is_deleted == False,  # noqa: E712
            func.upper(OnboardingTaskChecklist.status) != "COMPLETED",
        ]
        if role == "it_admin" and not is_hr_or_exec(ctx):
            onb_filters.append(func.upper(OnboardingTaskChecklist.category) == "IT")
        elif role == "manager" and hr_ids:
            onb_filters.append(OnboardingTaskChecklist.employee_id.in_(list(hr_ids)))
        pending_onb = int(
            (
                await session.execute(
                    select(func.count(OnboardingTaskChecklist.id))
                    .select_from(OnboardingTaskChecklist)
                    .join(Employee, OnboardingTaskChecklist.employee_id == Employee.id)
                    .where(and_(*onb_filters))
                )
            ).scalar()
            or 0
        )
        summary_data["pending_onboarding_tasks"] = pending_onb
        table_rows.append(["Pending Onboarding Tasks", pending_onb])

    return ok_output(
        ctx,
        module,
        tool_name,
        f"Workforce operational summary: {active_employees} active employee(s) across {len(dept_breakdown)} department(s).",
        data=summary_data,
        tables=[ToolTable(title="Workforce Operational Snapshot", headers=["Metric", "Value"], rows=table_rows)],
        charts=[ToolChart(title="Department Headcount", chart_type="bar", data=dept_breakdown)],
        result_count=1,
    )


# ---------------------------------------------------------------------------
# 33b. platform.get_summary
# ---------------------------------------------------------------------------


async def platform_get_summary(
    session: AsyncSession,
    ctx: AISecurityContextProtocol,
    params: Optional[PlatformGetSummaryInput | dict[str, Any]] = None,
) -> ToolExecutionOutput:
    """Return aggregate SaaS platform metrics strictly for Super Admin (never returns tenant PII)."""
    module = "platform"
    tool_name = "platform.get_summary"
    p = validate_params(params, PlatformGetSummaryInput)

    if not ctx.is_super_admin:
        return denied_output(
            ctx,
            module,
            tool_name,
            "Access denied: Platform summary is strictly restricted to Super Admin.",
        )

    company_rows = (
        await session.execute(
            select(Company.status, func.count(Company.id)).group_by(Company.status)
        )
    ).all()
    by_company_status = {str(st or "UNKNOWN").upper(): int(cnt or 0) for st, cnt in company_rows}
    total_companies = sum(by_company_status.values())
    active_companies = by_company_status.get("ACTIVE", 0)
    suspended_or_inactive = (
        by_company_status.get("SUSPENDED", 0)
        + by_company_status.get("INACTIVE", 0)
        + by_company_status.get("DISABLED", 0)
    )
    pending_companies = by_company_status.get("PENDING", 0)

    plan_breakdown: list[dict[str, Any]] = []
    if p.include_plan_breakdown:
        sub_rows = (
            await session.execute(
                select(Subscription.plan, Subscription.access_status, func.count(Subscription.id))
                .group_by(Subscription.plan, Subscription.access_status)
            )
        ).all()
        plan_breakdown = [
            {
                "plan": plan or "Starter",
                "access_status": acc_st or "ACTIVE",
                "count": int(cnt or 0),
            }
            for plan, acc_st, cnt in sub_rows
        ]

    user_agg = (
        await session.execute(
            select(
                func.count(User.id).label("total_users"),
                func.coalesce(func.sum(case((User.is_active == True, 1), else_=0)), 0).label("active_users"),  # noqa: E712
            ).where(User.is_deleted == False)  # noqa: E712
        )
    ).one()
    total_users = int(user_agg.total_users or 0)
    active_users = int(user_agg.active_users or 0)

    table_rows = [
        ["Total Companies", total_companies],
        ["Active Companies", active_companies],
        ["Pending Companies", pending_companies],
        ["Suspended / Inactive Companies", suspended_or_inactive],
        ["Total Platform Users (Non-Deleted)", total_users],
        ["Active Platform Users", active_users],
    ]
    for pb in plan_breakdown:
        table_rows.append([f"Subscription: {pb['plan']} ({pb['access_status']})", pb["count"]])

    return ok_output(
        ctx,
        module,
        tool_name,
        (
            f"Platform summary: {total_companies} companies ({active_companies} active, "
            f"{suspended_or_inactive} suspended/inactive), {total_users} platform user(s)."
        ),
        data={
            "total_companies": total_companies,
            "active_companies": active_companies,
            "pending_companies": pending_companies,
            "suspended_or_inactive_companies": suspended_or_inactive,
            "company_status_breakdown": by_company_status,
            "subscription_plans": plan_breakdown,
            "total_users": total_users,
            "active_users": active_users,
        },
        tables=[ToolTable(title="Platform Summary", headers=["Metric", "Count"], rows=table_rows)],
        charts=[
            ToolChart(
                title="Companies by Status",
                chart_type="bar",
                data=[{"status": st, "count": cnt} for st, cnt in by_company_status.items()],
            )
        ],
        result_count=1,
    )
