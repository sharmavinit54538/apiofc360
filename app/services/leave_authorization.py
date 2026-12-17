"""Centralized leave approval authorization, routing, and reassignment helpers.

Shared across web REST endpoints, executive dashboard endpoints, manager routes,
mobile PWA routes, WhatsApp bot workflows, and attachment access checks.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from app.core.exceptions import AppException, ForbiddenException, NotFoundException
from app.core.rbac import normalize_operational_role
from app.models.employee import Employee
from app.models.leave import LeaveApproverReassignment, LeaveRequest
from app.models.manager import Manager
from app.models.user import User

logger = logging.getLogger(__name__)

MISSING_REPORTING_EXECUTIVE_MESSAGE = (
    "Please assign an active Reporting Executive before applying for leave."
)

# SQL-matchable lowercase role strings corresponding to canonical HR_ADMIN & EXECUTIVE roles.
HR_ADMIN_DB_ROLES: tuple[str, ...] = (
    "hr_admin",
    "hr",
    "hr_manager",
    "admin",
    "company_admin",
)

EXECUTIVE_DB_ROLES: tuple[str, ...] = (
    "executive",
    "executive_cxo",
    "cxo",
    "ceo",
    "cto",
    "cfo",
    "coo",
    "cmo",
    "clo",
    "ciso",
    "cio",
    "chro",
    "cpo",
    "vp",
    "director",
)

_SAFE_AUTH_EMP_COLUMNS = (
    Employee.id,
    Employee.company_id,
    Employee.user_id,
    Employee.employee_id,
    Employee.first_name,
    Employee.last_name,
    Employee.designation,
    Employee.department,
    Employee.company_email,
    Employee.profile_photo_url,
    Employee.role,
    Employee.status,
    Employee.employment_status,
    Employee.is_active,
    Employee.is_deleted,
    Employee.reporting_manager_id,
    Employee.manager_id,
)

_SAFE_AUTH_USER_COLUMNS = (
    User.id,
    User.company_id,
    User.name,
    User.role,
    User.is_active,
    User.is_deleted,
    User.account_status,
)


def _raw_role_str(role_val: Any) -> str:
    if role_val is None:
        return ""
    if hasattr(role_val, "value"):
        return str(role_val.value or "").strip().lower()
    return str(role_val).strip().lower()


def normalize_leave_role(role_val: Any) -> str:
    """Normalize any role enum/string into one canonical lowercase OFC360 role."""
    raw = _raw_role_str(role_val)
    if not raw:
        return ""
    return normalize_operational_role({"role": raw})


def is_hr_admin_role(role_val: Any) -> bool:
    return normalize_leave_role(role_val) == "hr_admin"


def is_executive_role(role_val: Any) -> bool:
    return normalize_leave_role(role_val) == "executive"


def is_manager_role(role_val: Any) -> bool:
    return normalize_leave_role(role_val) == "manager"


def safe_profile_photo_url(url: str | None) -> str | None:
    if isinstance(url, str) and (
        url.startswith(("biometric/", "face_attendance/")) or "/biometric/" in url
    ):
        return None
    return url


def employee_display_name(emp: Employee | None, fallback: str = "Employee") -> str:
    if emp is None:
        return fallback
    first = (getattr(emp, "first_name", None) or "").strip()
    last = (getattr(emp, "last_name", None) or "").strip()
    full = f"{first} {last}".strip()
    return full or fallback


def format_leave_days(value: Any) -> str:
    try:
        num = float(value)
        if num.is_integer():
            return str(int(num))
        return f"{num:g}"
    except (TypeError, ValueError):
        return str(value)


def effective_reporting_manager_id(emp: Employee | None) -> uuid.UUID | None:
    if emp is None:
        return None
    return getattr(emp, "reporting_manager_id", None) or getattr(emp, "manager_id", None)


def is_employee_and_user_active(emp: Employee | None, user: User | None = None) -> bool:
    """Return True iff the employee (and linked user, when present) is strictly active."""
    if emp is None:
        return False
    if bool(getattr(emp, "is_deleted", False)):
        return False
    if getattr(emp, "is_active", True) is False:
        return False
    emp_status = str(getattr(emp, "status", "") or "").strip().upper()
    if emp_status != "ACTIVE":
        return False
    employment_status = str(getattr(emp, "employment_status", "") or "").strip().upper()
    if employment_status in {"EXITED", "TERMINATED"}:
        return False
    if getattr(emp, "user_id", None) is not None and user is not None:
        if bool(getattr(user, "is_deleted", False)):
            return False
        if getattr(user, "is_active", False) is False:
            return False
        acc_status = str(getattr(user, "account_status", "") or "ACTIVE").strip().upper()
        if acc_status in {"DEACTIVATED", "SUSPENDED", "INACTIVE"}:
            return False
    return True


_ApplicantUserAlias = aliased(User, name="leave_applicant_user")


def _is_db_hr_admin_expr():
    """SQL predicate matching leave requests whose applicant is an HR Admin (new or historical)."""
    emp_is_hr = func.lower(func.coalesce(Employee.role, "")).in_(HR_ADMIN_DB_ROLES)
    user_is_hr = (
        select(_ApplicantUserAlias.id)
        .select_from(_ApplicantUserAlias)
        .where(
            and_(
                _ApplicantUserAlias.id == Employee.user_id,
                func.lower(func.cast(_ApplicantUserAlias.role, _sa_string())).in_(HR_ADMIN_DB_ROLES),
            )
        )
        .correlate(Employee)
        .exists()
    )
    return or_(
        func.lower(func.coalesce(LeaveRequest.applicant_role, "")) == "hr_admin",
        and_(
            LeaveRequest.applicant_role.is_(None),
            or_(emp_is_hr, user_is_hr),
        ),
        user_is_hr,
    )


def _sa_string():
    from sqlalchemy import String
    return String(50)


def build_hr_admin_applicant_clause():
    """Public SQL clause selecting leave requests belonging to HR Admin applicants."""
    return _is_db_hr_admin_expr()


def build_non_hr_admin_applicant_clause():
    """Public SQL clause excluding leave requests belonging to HR Admin applicants."""
    return ~_is_db_hr_admin_expr()


async def _load_user_safe(session: AsyncSession, user_id: uuid.UUID | None) -> User | None:
    if not user_id:
        return None
    stmt = (
        select(User)
        .options(load_only(*_SAFE_AUTH_USER_COLUMNS))
        .where(User.id == user_id)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def _load_employee_safe(
    session: AsyncSession,
    *,
    employee_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    company_id: uuid.UUID | None = None,
) -> Employee | None:
    conds = []
    if employee_id is not None:
        conds.append(Employee.id == employee_id)
    elif user_id is not None:
        conds.append(Employee.user_id == user_id)
    else:
        return None
    if company_id is not None:
        conds.append(Employee.company_id == company_id)
    stmt = (
        select(Employee)
        .options(load_only(*_SAFE_AUTH_EMP_COLUMNS))
        .where(and_(*conds))
    )
    if user_id is not None and employee_id is None:
        stmt = stmt.where(Employee.is_deleted.is_(False))
    return (await session.execute(stmt)).scalar_one_or_none()


async def resolve_authoritative_role(
    session: AsyncSession,
    *,
    employee: Employee | None = None,
    user_id: uuid.UUID | None = None,
    fallback_role: str | None = None,
) -> tuple[str, User | None]:
    """Resolve the authoritative canonical role from DB User (preferred) then Employee/claim."""
    uid = user_id or (getattr(employee, "user_id", None) if employee is not None else None)
    user = await _load_user_safe(session, uid) if uid else None
    if user is not None:
        db_role = normalize_leave_role(user.role)
        if db_role:
            return db_role, user
    if employee is not None:
        emp_role = normalize_leave_role(getattr(employee, "role", None))
        if emp_role and emp_role != "employee":
            return emp_role, user
        fallback_norm = normalize_leave_role(fallback_role)
        if fallback_norm:
            return fallback_norm, user
        if emp_role:
            return emp_role, user
    return normalize_leave_role(fallback_role), user


async def resolve_assigned_executive_for_hr_admin(
    session: AsyncSession,
    hr_admin_employee: Employee,
    *,
    override_manager_id: uuid.UUID | None = None,
) -> tuple[Employee | None, User | None]:
    """Resolve and validate the active same-company Reporting Executive for an HR Admin.

    Returns (executive_employee, executive_user) if eligible; otherwise (None, None).
    """
    target_mgr_id = (
        override_manager_id
        if override_manager_id is not None
        else effective_reporting_manager_id(hr_admin_employee)
    )
    if not target_mgr_id:
        return None, None
    if target_mgr_id == hr_admin_employee.id:
        return None, None
    if not hr_admin_employee.company_id:
        return None, None

    candidate = await _load_employee_safe(
        session,
        employee_id=target_mgr_id,
        company_id=hr_admin_employee.company_id,
    )
    if candidate is None or candidate.company_id != hr_admin_employee.company_id:
        return None, None

    cand_role, cand_user = await resolve_authoritative_role(session, employee=candidate)
    if not is_executive_role(cand_role):
        return None, None
    if not is_employee_and_user_active(candidate, cand_user):
        return None, None
    if candidate.user_id is not None and cand_user is None:
        return None, None
    return candidate, cand_user


async def is_active_company_executive(
    session: AsyncSession,
    *,
    candidate_employee_id: uuid.UUID,
    company_id: uuid.UUID,
) -> tuple[bool, Employee | None, User | None]:
    """Validate whether candidate_employee_id is an active Executive inside company_id."""
    candidate = await _load_employee_safe(
        session,
        employee_id=candidate_employee_id,
        company_id=company_id,
    )
    if candidate is None or candidate.company_id != company_id:
        return False, None, None
    cand_role, cand_user = await resolve_authoritative_role(session, employee=candidate)
    if not is_executive_role(cand_role):
        return False, candidate, cand_user
    if not is_employee_and_user_active(candidate, cand_user):
        return False, candidate, cand_user
    if candidate.user_id is not None and cand_user is None:
        return False, candidate, cand_user
    return True, candidate, cand_user


async def list_active_company_executives(
    session: AsyncSession,
    *,
    company_id: uuid.UUID,
    search: str | None = None,
    limit: int = 50,
    exclude_employee_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    """Return active same-company Executives for searchable HR Admin dropdowns."""
    user_is_exec = select(User.id).where(
        and_(
            User.id == Employee.user_id,
            User.company_id == company_id,
            User.is_active.is_(True),
            User.is_deleted.is_(False),
            func.lower(func.cast(User.role, _sa_string())).in_(EXECUTIVE_DB_ROLES),
        )
    ).exists()
    emp_is_exec = and_(
        Employee.user_id.is_(None),
        func.lower(func.coalesce(Employee.role, "")).in_(EXECUTIVE_DB_ROLES),
    )

    conditions = [
        Employee.company_id == company_id,
        Employee.is_deleted.is_(False),
        Employee.is_active.is_(True),
        func.upper(func.coalesce(Employee.status, "")) == "ACTIVE",
        func.upper(func.coalesce(Employee.employment_status, "")).notin_(("EXITED", "TERMINATED")),
        or_(user_is_exec, emp_is_exec),
    ]
    if exclude_employee_id is not None:
        conditions.append(Employee.id != exclude_employee_id)
    if search and search.strip():
        pat = f"%{search.strip()}%"
        conditions.append(
            or_(
                Employee.first_name.ilike(pat),
                Employee.last_name.ilike(pat),
                Employee.employee_id.ilike(pat),
                Employee.designation.ilike(pat),
                Employee.department.ilike(pat),
                Employee.company_email.ilike(pat),
            )
        )

    stmt = (
        select(Employee)
        .options(load_only(*_SAFE_AUTH_EMP_COLUMNS))
        .where(and_(*conditions))
        .order_by(Employee.first_name.asc(), Employee.last_name.asc())
        .limit(max(1, min(limit, 100)))
    )
    rows = list((await session.execute(stmt)).scalars().all())
    results: list[dict[str, Any]] = []
    for emp in rows:
        # Final authoritative check to guarantee no downgraded/inactive linked users slip through.
        cand_role, cand_user = await resolve_authoritative_role(session, employee=emp)
        if not is_executive_role(cand_role) or not is_employee_and_user_active(emp, cand_user):
            continue
        results.append(
            {
                "id": emp.id,
                "employee_code": emp.employee_id,
                "full_name": employee_display_name(emp),
                "designation": emp.designation or "",
                "department": emp.department or "",
                "profile_photo_url": safe_profile_photo_url(emp.profile_photo_url),
                "company_email": emp.company_email,
                "is_active": True,
            }
        )
    return results


@dataclass(frozen=True)
class LeaveReviewAuthResult:
    """Verified authorization decision returned by authorize_leave_review()."""

    reviewer_user_id: uuid.UUID
    reviewer_role: str
    reviewer_employee_id: uuid.UUID | None
    reviewer_name: str
    applicant_role: str
    assigned_executive_id: uuid.UUID | None
    assigned_executive_user_id: uuid.UUID | None


async def authorize_leave_review(
    session: AsyncSession,
    *,
    leave: LeaveRequest,
    reviewer_user_id: uuid.UUID,
    reviewer_role: str | None,
    reviewer_company_id: uuid.UUID,
) -> LeaveReviewAuthResult:
    """Centralized, fail-closed authorization check shared by EVERY leave approval entry point.

    Enforces:
    - Active, same-company authenticated reviewer role from DB (never trusts stale claims alone)
    - Super Admin strictly denied from tenant leave approvals
    - No cross-company access (returns 404 to prevent IDOR enumeration)
    - Self-approval strictly denied for every role including HR Admin
    - HR Admin leave requests can ONLY be approved/rejected by their currently assigned active Executive
    - Other HR Admins, Managers, unassigned Executives, and Super Admins are strictly denied HR Admin leaves
    - Executives can ONLY review directly assigned HR Admin leave requests (never unrelated employees)
    - Existing Manager direct-report + can_approve_leave and HR Admin non-HR leave rules are preserved
    """
    # 1. Resolve authoritative reviewer identity from DB
    reviewer_user = await _load_user_safe(session, reviewer_user_id)
    if reviewer_user is not None:
        if bool(reviewer_user.is_deleted) or not bool(reviewer_user.is_active):
            raise ForbiddenException("Your account is inactive and cannot review leave requests.")
        acc_status = str(getattr(reviewer_user, "account_status", "") or "ACTIVE").strip().upper()
        if acc_status in {"DEACTIVATED", "SUSPENDED", "INACTIVE"}:
            raise ForbiddenException("Your account is inactive and cannot review leave requests.")
        if reviewer_user.company_id is not None and reviewer_user.company_id != reviewer_company_id:
            raise NotFoundException("Leave request not found.")
        eff_reviewer_role = normalize_leave_role(reviewer_user.role)
        reviewer_name = (reviewer_user.name or "").strip()
    else:
        eff_reviewer_role = normalize_leave_role(reviewer_role)
        reviewer_name = ""

    if eff_reviewer_role == "super_admin":
        raise ForbiddenException("Super Admin cannot approve or reject tenant leave requests.")
    if eff_reviewer_role not in {"hr_admin", "manager", "executive"}:
        raise ForbiddenException("Access denied.")

    # 2. Tenant isolation (IDOR prevention)
    emp = leave.employee
    if emp is None or emp.company_id != reviewer_company_id or bool(getattr(emp, "is_deleted", False)):
        raise NotFoundException("Leave request not found.")

    reviewer_emp = await _load_employee_safe(
        session,
        user_id=reviewer_user_id,
        company_id=reviewer_company_id,
    )
    if not reviewer_name and reviewer_emp is not None:
        reviewer_name = employee_display_name(reviewer_emp, fallback="Reviewer")

    # 3. Self-approval guard (always denied)
    if emp.user_id == reviewer_user_id or (
        reviewer_emp is not None and reviewer_emp.id == emp.id
    ):
        raise ForbiddenException("You cannot approve or reject your own leave request.")

    # 4. Determine applicant's authoritative role
    current_applicant_role, _ = await resolve_authoritative_role(session, employee=emp)
    stored_applicant_role = normalize_leave_role(getattr(leave, "applicant_role", None))
    is_hr_applicant = (
        stored_applicant_role == "hr_admin" or current_applicant_role == "hr_admin"
    )
    eff_applicant_role = "hr_admin" if is_hr_applicant else (stored_applicant_role or current_applicant_role or "employee")

    # 5A. HR Admin leave request: strictly assigned active Executive ONLY
    if is_hr_applicant:
        if eff_reviewer_role != "executive":
            raise ForbiddenException(
                "HR Admin leave requests can only be approved or rejected by their assigned active Reporting Executive."
            )
        if reviewer_emp is None or not is_employee_and_user_active(reviewer_emp, reviewer_user):
            raise ForbiddenException("An active Executive employee profile is required to review HR Admin leave requests.")

        assigned_exec, assigned_exec_user = await resolve_assigned_executive_for_hr_admin(session, emp)

        # For already-reviewed requests (idempotent replay), allow the original reviewing Executive
        # if they are still authorized or the current assigned Executive.
        if leave.status != "PENDING":
            was_original_reviewer = (
                leave.reviewed_by_id == reviewer_user_id
                or (
                    leave.assigned_approver_id is not None
                    and leave.assigned_approver_id == reviewer_emp.id
                )
            )
            is_current_assigned = assigned_exec is not None and assigned_exec.id == reviewer_emp.id
            if not (was_original_reviewer or is_current_assigned):
                raise ForbiddenException(
                    "You are not authorized to review this HR Admin leave request."
                )
            return LeaveReviewAuthResult(
                reviewer_user_id=reviewer_user_id,
                reviewer_role=eff_reviewer_role,
                reviewer_employee_id=reviewer_emp.id,
                reviewer_name=reviewer_name or employee_display_name(reviewer_emp, fallback="Executive"),
                applicant_role=eff_applicant_role,
                assigned_executive_id=assigned_exec.id if assigned_exec else leave.assigned_approver_id,
                assigned_executive_user_id=assigned_exec_user.id if assigned_exec_user else None,
            )

        if assigned_exec is None:
            raise ForbiddenException(
                "No active Reporting Executive is assigned to this HR Admin."
            )
        if reviewer_emp.id != assigned_exec.id:
            raise ForbiddenException(
                "You can only review leave requests for HR Admins directly assigned to you."
            )

        return LeaveReviewAuthResult(
            reviewer_user_id=reviewer_user_id,
            reviewer_role=eff_reviewer_role,
            reviewer_employee_id=reviewer_emp.id,
            reviewer_name=reviewer_name or employee_display_name(assigned_exec, fallback="Executive"),
            applicant_role=eff_applicant_role,
            assigned_executive_id=assigned_exec.id,
            assigned_executive_user_id=assigned_exec_user.id if assigned_exec_user else assigned_exec.user_id,
        )

    # 5B. Non-HR Admin leave request: Executives are strictly forbidden
    if eff_reviewer_role == "executive":
        raise ForbiddenException(
            "Executives can only review leave requests for their directly assigned HR Admins."
        )

    # 5C. Manager reviewing non-HR direct report
    if eff_reviewer_role == "manager":
        mgr_profile = (
            await session.execute(
                select(Manager).where(
                    Manager.user_id == reviewer_user_id,
                    Manager.company_id == reviewer_company_id,
                    Manager.is_deleted.is_(False),
                )
            )
        ).scalars().first()
        if mgr_profile is not None and not mgr_profile.can_approve_leave:
            raise ForbiddenException(
                "You do not have permission to approve or reject leave requests."
            )
        mgr_emp_id = reviewer_emp.id if reviewer_emp is not None else None
        if not mgr_emp_id or (emp.reporting_manager_id != mgr_emp_id and emp.manager_id != mgr_emp_id):
            raise ForbiddenException(
                "You can only review leave requests for your direct reports."
            )

    # 5D. HR Admin reviewing non-HR employee/manager
    return LeaveReviewAuthResult(
        reviewer_user_id=reviewer_user_id,
        reviewer_role=eff_reviewer_role,
        reviewer_employee_id=reviewer_emp.id if reviewer_emp else None,
        reviewer_name=reviewer_name or ("HR Admin" if eff_reviewer_role == "hr_admin" else "Manager"),
        applicant_role=eff_applicant_role,
        assigned_executive_id=leave.assigned_approver_id,
        assigned_executive_user_id=None,
    )


async def authorize_leave_view(
    session: AsyncSession,
    *,
    leave: LeaveRequest,
    viewer_user_id: uuid.UUID,
    viewer_role: str | None,
    viewer_company_id: uuid.UUID,
) -> tuple[str, Employee | None]:
    """Centralized read authorization for a single leave request (and its attachments)."""
    viewer_user = await _load_user_safe(session, viewer_user_id)
    if viewer_user is not None:
        if bool(viewer_user.is_deleted) or not bool(viewer_user.is_active):
            raise ForbiddenException("Your account is inactive.")
        if viewer_user.company_id is not None and viewer_user.company_id != viewer_company_id:
            raise NotFoundException("Leave request not found.")
        eff_role = normalize_leave_role(viewer_user.role)
    else:
        eff_role = normalize_leave_role(viewer_role)

    if eff_role == "super_admin":
        raise ForbiddenException("Super Admin cannot access tenant leave requests.")

    emp = leave.employee
    if emp is None or emp.company_id != viewer_company_id or bool(getattr(emp, "is_deleted", False)):
        raise NotFoundException("Leave request not found.")

    viewer_emp = await _load_employee_safe(
        session, user_id=viewer_user_id, company_id=viewer_company_id
    )

    # Owner can always view their own leave request.
    if emp.user_id == viewer_user_id or (viewer_emp is not None and viewer_emp.id == emp.id):
        return eff_role, viewer_emp

    current_applicant_role, _ = await resolve_authoritative_role(session, employee=emp)
    stored_applicant_role = normalize_leave_role(getattr(leave, "applicant_role", None))
    is_hr_applicant = stored_applicant_role == "hr_admin" or current_applicant_role == "hr_admin"

    if eff_role == "hr_admin":
        if is_hr_applicant:
            raise NotFoundException("Leave request not found.")
        return eff_role, viewer_emp

    if eff_role == "executive":
        if not is_hr_applicant or viewer_emp is None or not is_employee_and_user_active(viewer_emp, viewer_user):
            raise NotFoundException("Leave request not found.")
        assigned_exec, _ = await resolve_assigned_executive_for_hr_admin(session, emp)
        if leave.status == "PENDING":
            if assigned_exec is not None and assigned_exec.id == viewer_emp.id:
                return eff_role, viewer_emp
            raise NotFoundException("Leave request not found.")
        # Historical non-pending HR Admin leaves: visible to reviewer or recorded assigned Executive.
        if (
            leave.reviewed_by_id == viewer_user_id
            or leave.approved_by_id == viewer_user_id
            or (leave.assigned_approver_id is not None and leave.assigned_approver_id == viewer_emp.id)
        ):
            return eff_role, viewer_emp
        raise NotFoundException("Leave request not found.")

    if eff_role == "manager":
        if is_hr_applicant or viewer_emp is None:
            raise NotFoundException("Leave request not found.")
        if emp.reporting_manager_id == viewer_emp.id or emp.manager_id == viewer_emp.id:
            return eff_role, viewer_emp
        raise NotFoundException("Leave request not found.")

    raise NotFoundException("Leave request not found.")


async def sync_hr_admin_reporting_executive_change(
    session: AsyncSession,
    *,
    employee: Employee,
    previous_manager_id: uuid.UUID | None,
    new_manager_id: uuid.UUID | None,
    changed_by_user_id: uuid.UUID | None,
    reason: str | None = None,
) -> list[dict[str, Any]]:
    """Reassign pending HR Admin leave requests atomically when their Reporting Executive changes.

    Returns notification payloads to be dispatched AFTER session.commit().
    """
    if previous_manager_id == new_manager_id:
        return []
    if not employee.company_id:
        return []

    applicant_role, _ = await resolve_authoritative_role(session, employee=employee)
    if applicant_role != "hr_admin":
        # Check if there are any pending leaves explicitly marked hr_admin
        pending_hr_check = await session.scalar(
            select(LeaveRequest.id)
            .where(
                LeaveRequest.employee_id == employee.id,
                LeaveRequest.status == "PENDING",
                func.lower(func.coalesce(LeaveRequest.applicant_role, "")) == "hr_admin",
            )
            .limit(1)
        )
        if pending_hr_check is None:
            return []

    pending_leaves = list(
        (
            await session.execute(
                select(LeaveRequest)
                .where(
                    LeaveRequest.employee_id == employee.id,
                    LeaveRequest.status == "PENDING",
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not pending_leaves:
        return []

    prev_exec = (
        await _load_employee_safe(session, employee_id=previous_manager_id, company_id=employee.company_id)
        if previous_manager_id
        else None
    )
    new_exec = (
        await _load_employee_safe(session, employee_id=new_manager_id, company_id=employee.company_id)
        if new_manager_id
        else None
    )
    new_exec_valid = False
    new_exec_user: User | None = None
    if new_exec is not None:
        role_val, new_exec_user = await resolve_authoritative_role(session, employee=new_exec)
        new_exec_valid = is_executive_role(role_val) and is_employee_and_user_active(new_exec, new_exec_user)

    effective_new_exec_id = new_exec.id if (new_exec is not None and new_exec_valid) else None
    hr_name = employee_display_name(employee, fallback="HR Admin")

    notifications_to_send: list[dict[str, Any]] = []
    for leave in pending_leaves:
        old_assigned = leave.assigned_approver_id or previous_manager_id
        if old_assigned == effective_new_exec_id and leave.assigned_approver_id == effective_new_exec_id:
            continue
        leave.applicant_role = "hr_admin"
        leave.assigned_approver_id = effective_new_exec_id

        reassignment = LeaveApproverReassignment(
            id=uuid.uuid4(),
            company_id=employee.company_id,
            leave_request_id=leave.id,
            applicant_id=employee.id,
            applicant_role="hr_admin",
            previous_executive_id=old_assigned,
            new_executive_id=effective_new_exec_id,
            changed_by_user_id=changed_by_user_id,
            reason=reason or "Reporting Executive updated",
        )
        session.add(reassignment)
        await session.flush()

        days_str = format_leave_days(leave.total_days)
        if new_exec is not None and new_exec_valid and (new_exec_user is not None or new_exec.user_id):
            new_uid = new_exec_user.id if new_exec_user is not None else new_exec.user_id
            notifications_to_send.append(
                {
                    "company_id": employee.company_id,
                    "recipient_ids": [new_uid],
                    "type": "leave.requested",
                    "category": "leave",
                    "module": "leave",
                    "title": f"Leave Request Assigned: {hr_name}",
                    "body": f"New leave request from {hr_name} for {days_str} day(s).",
                    "link": f"/dashboard/executive/leave-approvals?requestId={leave.id}",
                    "priority": "normal",
                    "entity": {"type": "leave_request", "id": str(leave.id)},
                    "actor_id": changed_by_user_id or employee.user_id,
                    "dedupe_key": f"leave:{leave.id}:exec:{new_uid}:reassigned:{reassignment.id}",
                }
            )
        if prev_exec is not None and prev_exec.user_id and prev_exec.id != effective_new_exec_id:
            notifications_to_send.append(
                {
                    "company_id": employee.company_id,
                    "recipient_ids": [prev_exec.user_id],
                    "type": "leave.reassigned",
                    "category": "leave",
                    "module": "leave",
                    "title": f"Leave Approval Reassigned: {hr_name}",
                    "body": f"Pending leave request from {hr_name} for {days_str} day(s) has been reassigned.",
                    "link": "/dashboard/executive/leave-approvals",
                    "priority": "normal",
                    "entity": {"type": "leave_request", "id": str(leave.id)},
                    "actor_id": changed_by_user_id,
                    "dedupe_key": f"leave:{leave.id}:exec:{prev_exec.user_id}:revoked:{reassignment.id}",
                }
            )
        if effective_new_exec_id is None and employee.user_id:
            notifications_to_send.append(
                {
                    "company_id": employee.company_id,
                    "recipient_ids": [employee.user_id],
                    "type": "leave.approver_missing",
                    "category": "leave",
                    "module": "leave",
                    "title": "Reporting Executive Required",
                    "body": MISSING_REPORTING_EXECUTIVE_MESSAGE,
                    "link": f"/dashboard/leaves?requestId={leave.id}",
                    "priority": "high",
                    "entity": {"type": "leave_request", "id": str(leave.id)},
                    "actor_id": changed_by_user_id,
                    "dedupe_key": f"leave:{leave.id}:approver_missing:{reassignment.id}",
                }
            )

    return notifications_to_send


async def collect_pending_leave_notifications_on_executive_deactivation(
    session: AsyncSession,
    *,
    executive_employee: Employee,
    actor_user_id: uuid.UUID | None,
) -> list[dict[str, Any]]:
    """Notify HR Admins whose pending leave requests depended on a deactivated/deleted Executive."""
    if not executive_employee.company_id:
        return []
    stmt = (
        select(LeaveRequest, Employee)
        .join(Employee, LeaveRequest.employee_id == Employee.id)
        .where(
            Employee.company_id == executive_employee.company_id,
            Employee.is_deleted.is_(False),
            LeaveRequest.status == "PENDING",
            or_(
                LeaveRequest.assigned_approver_id == executive_employee.id,
                Employee.reporting_manager_id == executive_employee.id,
                Employee.manager_id == executive_employee.id,
            ),
            _is_db_hr_admin_expr(),
        )
    )
    rows = (await session.execute(stmt)).all()
    notifications: list[dict[str, Any]] = []
    seen_users: set[uuid.UUID] = set()
    for leave, hr_emp in rows:
        # Leave stays PENDING so it is never permanently blocked; mark assigned_approver_id cleared
        if leave.assigned_approver_id == executive_employee.id:
            leave.assigned_approver_id = None
        if hr_emp.user_id and hr_emp.user_id not in seen_users:
            seen_users.add(hr_emp.user_id)
            notifications.append(
                {
                    "company_id": executive_employee.company_id,
                    "recipient_ids": [hr_emp.user_id],
                    "type": "leave.approver_inactive",
                    "category": "leave",
                    "module": "leave",
                    "title": "Reporting Executive Inactive",
                    "body": "Your assigned Reporting Executive is no longer active. Please assign an active Reporting Executive to process your pending leave request.",
                    "link": f"/dashboard/leaves?requestId={leave.id}",
                    "priority": "high",
                    "entity": {"type": "leave_request", "id": str(leave.id)},
                    "actor_id": actor_user_id,
                    "dedupe_key": f"leave:{leave.id}:exec_inactive:{executive_employee.id}",
                }
            )
    return notifications


async def dispatch_leave_notifications(
    session: AsyncSession,
    payloads: list[dict[str, Any]],
) -> None:
    """Persist and SSE-broadcast collected post-commit leave notifications safely."""
    if not payloads:
        return
    from app.services import notification_service

    all_created = []
    for item in payloads:
        try:
            created = await notification_service.notify(
                session,
                broadcast=False,
                **item,
            )
            all_created.extend(created)
        except Exception as exc:
            logger.warning("Failed to dispatch leave notification: %s", exc, exc_info=True)
    if all_created:
        try:
            await session.commit()
            notification_service.broadcast_notifications(all_created)
        except Exception as exc:
            logger.warning("Failed committing/broadcasting leave notifications: %s", exc, exc_info=True)
            try:
                await session.rollback()
            except Exception:
                pass
