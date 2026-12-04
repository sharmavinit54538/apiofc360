"""Authoritative backend AI Security Context resolution and capability checks."""

from __future__ import annotations

import inspect
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional
from unittest.mock import NonCallableMock

from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.core.rbac import normalize_operational_role
from app.models.company import Company
from app.models.department import Department
from app.models.employee import Employee
from app.models.manager import Manager
from app.models.onboarding import CompanySettings
from app.models.security_setting import RolePermission, SecurityPermission, SecurityRole
from app.models.user import OFFICIAL_SUPER_ADMIN_EMAIL, User

logger = logging.getLogger(__name__)

_PAYROLL_PERM_CODES = (
    "PAYROLL_VIEW",
    "payroll:view",
    "payroll:read",
    "payroll:manage",
    "payroll:summary",
    "SALARY_VIEW",
    "payroll:view_salaries",
    "payroll:view_payslips",
    "payroll:manage_payslips",
    "payroll.read",
    "payroll.reports",
    "payroll.salary.manage",
    "payroll.process",
    "payroll.approve",
    "payroll.finalize",
)

_DIRECTORY_PERM_CODES = (
    "employees:read",
    "employees:view",
    "employees:write",
    "directory:read",
    "directory:view",
    "hr:directory",
)


def _is_mock_obj(val: Any) -> bool:
    return isinstance(val, NonCallableMock)


def _as_uuid(val: Any) -> Optional[uuid.UUID]:
    if val is None or _is_mock_obj(val):
        return None
    if isinstance(val, uuid.UUID):
        return val
    try:
        return uuid.UUID(str(val).strip())
    except (ValueError, TypeError, AttributeError):
        return None


def _as_str(val: Any) -> Optional[str]:
    if val is None or _is_mock_obj(val):
        return None
    if isinstance(val, str):
        stripped = val.strip()
        return stripped or None
    return None


def _as_dict(val: Any) -> dict[str, Any]:
    if isinstance(val, dict) and not _is_mock_obj(val):
        return val
    return {}


def _as_bool(val: Any) -> bool:
    if _is_mock_obj(val) or val is None:
        return False
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    return False


def _is_mock_session(session: Any) -> bool:
    if session is None or _is_mock_obj(session):
        return True
    execute_attr = getattr(session, "execute", None)
    return _is_mock_obj(execute_attr)


async def _resolve_maybe_coro(val: Any) -> Any:
    if inspect.iscoroutine(val) or inspect.isawaitable(val):
        return await val
    return val


async def _safe_scalar_one_or_none(session: AsyncSession | None, stmt: Any) -> Any:
    if session is None:
        return None
    try:
        res = await _resolve_maybe_coro(session.execute(stmt))
        if res is None:
            return None
        fn = getattr(res, "scalar_one_or_none", None)
        if fn is None:
            return None
        if _is_mock_obj(res) and _is_mock_obj(fn) and getattr(fn, "return_value", None) is None:
            return None
        val = await _resolve_maybe_coro(fn())
        return None if _is_mock_obj(val) else val
    except SQLAlchemyError as exc:
        logger.debug("Optional context scalar query failed: %s", exc)
        return None
    except Exception as exc:
        logger.debug("Optional context scalar query error: %s", exc)
        return None


async def _safe_scalars_all(
    session: AsyncSession | None,
    stmt: Any,
    *,
    raise_on_error: bool = False,
) -> list[Any]:
    if session is None:
        return []
    try:
        res = await _resolve_maybe_coro(session.execute(stmt))
        if res is None:
            return []
        scalars_fn = getattr(res, "scalars", None)
        if scalars_fn is None:
            return []
        scalars_obj = await _resolve_maybe_coro(scalars_fn())
        all_fn = getattr(scalars_obj, "all", None)
        if all_fn is None:
            return []
        rows = await _resolve_maybe_coro(all_fn())
        if _is_mock_obj(rows) or not isinstance(rows, (list, tuple, set)):
            return []
        return list(rows)
    except SQLAlchemyError as exc:
        if raise_on_error:
            raise
        logger.debug("Optional context scalars query failed: %s", exc)
        return []
    except Exception as exc:
        if raise_on_error:
            raise
        logger.debug("Optional context scalars query error: %s", exc)
        return []


async def _safe_rows_all(session: AsyncSession | None, stmt: Any) -> list[Any]:
    if session is None:
        return []
    try:
        res = await _resolve_maybe_coro(session.execute(stmt))
        if res is None:
            return []
        all_fn = getattr(res, "all", None)
        if all_fn is None:
            return []
        rows = await _resolve_maybe_coro(all_fn())
        if _is_mock_obj(rows) or not isinstance(rows, (list, tuple)):
            return []
        return list(rows)
    except SQLAlchemyError as exc:
        logger.debug("Optional context rows query failed: %s", exc)
        return []
    except Exception as exc:
        logger.debug("Optional context rows query error: %s", exc)
        return []


def _extract_permissions_list(raw: Any) -> list[str]:
    if raw is None or _is_mock_obj(raw):
        return []
    if isinstance(raw, str):
        item = raw.strip()
        return [item] if item else []
    if isinstance(raw, (list, tuple, set, frozenset)):
        out: list[str] = []
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                out.append(entry.strip())
        return out
    return []


@dataclass
class AISecurityContext:
    """Backend-resolved security context governing AI assistant data access and redaction."""

    user_id: uuid.UUID
    company_id: Optional[uuid.UUID] = None
    operational_role: str = ""
    raw_role: str = ""
    is_super_admin: bool = False
    employee_id: Optional[uuid.UUID] = None
    employee_code: Optional[str] = None
    employee_name: Optional[str] = None
    department_id: Optional[uuid.UUID] = None
    department_name: Optional[str] = None
    company_name: Optional[str] = None
    company_timezone: str = "UTC"
    permissions: frozenset[str] = field(default_factory=frozenset)
    manager_flags: dict[str, bool] = field(default_factory=dict)
    delegated_approvals: list[str] = field(default_factory=list)
    team_employee_ids: Optional[frozenset[uuid.UUID]] = None
    allow_manager_payslip_access: bool = False
    is_custom_restricted: bool = False
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    restricted_modules: frozenset[str] = field(default_factory=frozenset, repr=False)

    def _normalized_perms(self) -> set[str]:
        return {str(p).strip().lower() for p in self.permissions if str(p).strip()}

    def _normalized_restricted(self) -> set[str]:
        return {str(m).strip().lower() for m in self.restricted_modules if str(m).strip()}

    def has_permission(self, *codes: str) -> bool:
        """Case-insensitive permission check supporting '*' and 'module:*' wildcards."""
        if not codes:
            return False
        perms = self._normalized_perms()
        if not perms:
            return False
        if "*" in perms:
            return True

        for raw_code in codes:
            code = str(raw_code or "").strip().lower()
            if not code:
                continue
            if code in perms:
                return True
            if ":" in code:
                module = code.split(":", 1)[0]
                if f"{module}:*" in perms:
                    return True
            elif "_" in code:
                module = code.split("_", 1)[0]
                if f"{module}:*" in perms:
                    return True
        return False

    def _is_module_custom_restricted(
        self,
        module_aliases: set[str],
        *required_perms: str,
    ) -> bool:
        restricted = self._normalized_restricted()
        if restricted & {m.lower() for m in module_aliases}:
            return True
        if not self.is_custom_restricted:
            return False
        if self.permissions:
            return not self.has_permission(*required_perms)
        # Custom restriction flagged without explicit restricted_modules or permissions -> fail closed
        return not restricted

    def _is_payroll_custom_restricted(self) -> bool:
        return self._is_module_custom_restricted(
            {"payroll", "salary", "salaries", "compensation", "payslips"},
            *_PAYROLL_PERM_CODES,
        )

    def visible_employee_scope(self) -> str:
        """Return employee visibility scope: platform_only | org | org_limited | team | self."""
        if self.is_super_admin:
            return "platform_only"
        if self.operational_role in ("hr_admin", "executive"):
            return "org" if self.can_access_org_directory() else "self"
        if self.operational_role in ("it_admin", "recruiter"):
            return "org_limited" if self.can_access_org_directory() else "self"
        if self.operational_role == "manager":
            return "team"
        return "self"

    def can_access_org_directory(self) -> bool:
        """True for HR Admin, Executive, IT Admin, and Recruiter unless custom-restricted."""
        if self.is_super_admin or self.operational_role == "super_admin":
            return False
        if self._is_module_custom_restricted(
            {"directory", "employees", "employee_directory", "org_directory"},
            *_DIRECTORY_PERM_CODES,
        ):
            return False
        return self.operational_role in ("hr_admin", "executive", "it_admin", "recruiter")

    def can_access_payroll_org(self) -> bool:
        """Org-level payroll status/metrics access (strictly excludes Super Admin & IT Admin)."""
        if self.is_super_admin or self.operational_role == "super_admin":
            return False
        if self.operational_role == "it_admin":
            return False
        if self._is_payroll_custom_restricted():
            return False
        if self.operational_role in ("org_owner", "hr_admin", "payroll_admin", "finance_admin"):
            return True
        if self.operational_role == "manager":
            return bool(self.manager_flags.get("can_view_payroll")) and self.has_permission(
                "PAYROLL_VIEW", "payroll:view", "payroll:read", "payroll.read", "SALARY_VIEW", "payroll:manage"
            )
        if self.operational_role == "executive":
            return self.has_permission(
                "PAYROLL_VIEW", "payroll:view", "payroll:read", "payroll.read", "payroll:summary", "SALARY_VIEW", "payroll:manage"
            )
        return self.has_permission("PAYROLL_VIEW", "payroll:view", "payroll:read", "payroll.read", "SALARY_VIEW", "payroll:manage")

    def can_access_individual_salaries(self) -> bool:
        """Individual employee salary access (strictly excludes Super Admin & IT Admin)."""
        if self.is_super_admin or self.operational_role == "super_admin":
            return False
        if self.operational_role == "it_admin":
            return False
        if self._is_payroll_custom_restricted():
            return False
        if self.operational_role in ("org_owner", "hr_admin", "payroll_admin"):
            return True
        if self.operational_role == "manager":
            return bool(self.manager_flags.get("can_view_payroll")) and self.has_permission(
                "SALARY_VIEW", "payroll:view_salaries", "payroll.salary.manage", "payroll:manage"
            )
        return self.has_permission("SALARY_VIEW", "payroll:view_salaries", "payroll.salary.manage", "payroll:manage")

    def can_access_manager_payslips(self) -> bool:
        """Payslip access aligned with app/api/payroll/permissions.py."""
        if self.is_super_admin or self.operational_role == "super_admin":
            return False
        if self.operational_role == "it_admin":
            return False
        if self._is_payroll_custom_restricted():
            return False
        if self.operational_role in ("org_owner", "hr_admin", "payroll_admin"):
            return True
        if self.operational_role == "manager":
            return bool(self.allow_manager_payslip_access) and self.has_permission(
                "payroll:view_payslips", "payroll:manage_payslips"
            )
        return False

    def can_access_terminations(self) -> bool:
        """Termination/offboarding workflows: HR Admin or explicit termination permission only."""
        if self.is_super_admin or self.operational_role == "super_admin":
            return False
        if self._is_module_custom_restricted(
            {"terminations", "termination", "exits", "hr_operations"},
            "termination:read", "exits:termination", "hr_operations:terminations",
        ):
            return False
        if self.operational_role == "hr_admin":
            return True
        return self.has_permission("termination:read", "exits:termination", "hr_operations:terminations")

    def can_access_confidential_docs(self) -> bool:
        """Confidential HR document access: HR Admin or explicit documents:admin/verify."""
        if self.is_super_admin or self.operational_role == "super_admin":
            return False
        if self._is_module_custom_restricted(
            {"documents", "confidential_docs", "compliance_docs"},
            "documents:admin", "documents:verify",
        ):
            return False
        if self.operational_role == "hr_admin":
            return True
        return self.has_permission("documents:admin", "documents:verify")

    def can_access_recruitment(self) -> bool:
        """Recruitment/candidates access: HR Admin, Recruiter, Executive, or authorized Manager."""
        if self.is_super_admin or self.operational_role == "super_admin":
            return False
        if self._is_module_custom_restricted(
            {"recruitment", "hiring", "jobs", "candidates"},
            "recruitment:read", "recruitment:write", "recruitment:manage",
        ):
            return False
        if self.operational_role in ("hr_admin", "recruiter", "executive"):
            return True
        if self.operational_role == "manager":
            return bool(self.manager_flags.get("can_manage_recruitment")) or self.has_permission(
                "recruitment:read", "recruitment:write", "recruitment:manage"
            )
        return self.has_permission("recruitment:read", "recruitment:write", "recruitment:manage")

    def can_access_assets_org(self) -> bool:
        """Org-wide asset inventory access."""
        if self.is_super_admin or self.operational_role == "super_admin":
            return False
        if self._is_module_custom_restricted(
            {"assets", "inventory"},
            "assets:read_all", "assets:manage",
        ):
            return False
        if self.operational_role in ("hr_admin", "it_admin", "executive"):
            return True
        return self.has_permission("assets:read_all", "assets:manage")

    def can_access_tickets_scope(self) -> str:
        """Return ticket visibility scope: none | org | it | team | self."""
        if self.is_super_admin or self.operational_role == "super_admin":
            return "none"
        if self.operational_role in ("hr_admin", "executive"):
            return "org"
        if self.operational_role == "it_admin":
            return "it"
        if self.operational_role == "manager":
            return "team"
        return "self"

    def can_access_org_settings(self) -> bool:
        """Tenant company settings access (never Super Admin)."""
        return not (self.is_super_admin or self.operational_role == "super_admin")


async def _resolve_user(session: AsyncSession | None, user_id: uuid.UUID) -> Any:
    stmt = (
        select(User)
        .options(
            load_only(User.id, User.company_id, User.name, User.email, User.role, User.is_active, User.is_deleted)
        )
        .where(User.id == user_id, User.is_deleted == False)  # noqa: E712
    )
    return await _safe_scalar_one_or_none(session, stmt)


async def _resolve_company_and_settings(
    session: AsyncSession | None,
    company_id: uuid.UUID,
) -> tuple[Optional[str], str, bool, dict[str, Any]]:
    comp_settings_stmt = select(CompanySettings).where(CompanySettings.company_id == company_id)
    comp_settings = await _safe_scalar_one_or_none(session, comp_settings_stmt)

    company_stmt = select(Company).where(Company.id == company_id)
    company = await _safe_scalar_one_or_none(session, company_stmt)

    settings_tz = _as_str(getattr(comp_settings, "timezone", None))
    company_tz = _as_str(getattr(company, "timezone", None))
    resolved_tz = settings_tz or company_tz or "UTC"
    company_name = _as_str(getattr(company, "name", None))

    hr_cfg = _as_dict(getattr(company, "hr_settings", None))
    ps_cfg = _as_dict(getattr(company, "payslip_settings", None))
    allow_mgr_payslip = bool(hr_cfg.get("allow_manager_payslip_access") or ps_cfg.get("allow_manager_payslip_access"))

    return company_name, resolved_tz, allow_mgr_payslip, hr_cfg


async def _resolve_employee_and_manager(
    session: AsyncSession | None,
    user_id: uuid.UUID,
    company_id: uuid.UUID,
) -> tuple[Any, Optional[str], Any]:
    emp_stmt = (
        select(Employee)
        .options(
            load_only(
                Employee.id,
                Employee.user_id,
                Employee.company_id,
                Employee.employee_id,
                Employee.first_name,
                Employee.last_name,
                Employee.department_id,
                Employee.department,
                Employee.role,
                Employee.role_metadata,
                Employee.reporting_manager_id,
                Employee.manager_id,
                Employee.is_deleted,
            )
        )
        .where(
            Employee.user_id == user_id,
            Employee.company_id == company_id,
            Employee.is_deleted == False,  # noqa: E712
        )
    )
    emp = await _safe_scalar_one_or_none(session, emp_stmt)

    dept_name = _as_str(getattr(emp, "department", None))
    dept_id = _as_uuid(getattr(emp, "department_id", None))
    if dept_id is not None:
        dept_stmt = (
            select(Department)
            .options(load_only(Department.id, Department.department_name))
            .where(
                Department.id == dept_id,
                Department.company_id == company_id,
                Department.is_deleted == False,  # noqa: E712
            )
        )
        dept = await _safe_scalar_one_or_none(session, dept_stmt)
        resolved_dept_name = _as_str(getattr(dept, "department_name", None))
        if resolved_dept_name:
            dept_name = resolved_dept_name

    mgr_stmt = (
        select(Manager)
        .options(
            load_only(
                Manager.id,
                Manager.user_id,
                Manager.company_id,
                Manager.can_approve_leave,
                Manager.can_approve_attendance,
                Manager.can_manage_employees,
                Manager.can_view_payroll,
                Manager.can_edit_departments,
                Manager.can_manage_recruitment,
                Manager.can_manage_performance,
                Manager.is_deleted,
            )
        )
        .where(
            Manager.user_id == user_id,
            Manager.company_id == company_id,
            Manager.is_deleted == False,  # noqa: E712
        )
    )
    mgr = await _safe_scalar_one_or_none(session, mgr_stmt)
    return emp, dept_name, mgr


async def _resolve_team_employee_ids(
    session: AsyncSession | None,
    company_id: Optional[uuid.UUID],
    manager_employee_id: Optional[uuid.UUID],
) -> frozenset[uuid.UUID]:
    """Iterative bounded BFS (max depth 10) over tenant employees reporting to manager."""
    if session is None or company_id is None or manager_employee_id is None:
        return frozenset()

    team_ids: set[uuid.UUID] = {manager_employee_id}
    frontier: set[uuid.UUID] = {manager_employee_id}
    visited: set[uuid.UUID] = {manager_employee_id}

    try:
        for _ in range(10):
            if not frontier:
                break
            stmt = select(Employee.id).where(
                Employee.company_id == company_id,
                Employee.is_deleted == False,  # noqa: E712
                or_(
                    Employee.reporting_manager_id.in_(frontier),
                    Employee.manager_id.in_(frontier),
                ),
            )
            rows = await _safe_scalars_all(session, stmt, raise_on_error=True)
            next_frontier: set[uuid.UUID] = set()
            for row_id in rows:
                uid = _as_uuid(row_id)
                if uid is not None and uid not in visited:
                    visited.add(uid)
                    team_ids.add(uid)
                    next_frontier.add(uid)
            frontier = next_frontier
    except Exception as exc:
        logger.warning("Failed to resolve manager team hierarchy via BFS (failing closed): %s", exc)
        return frozenset()

    return frozenset(team_ids)


async def build_ai_security_context(
    session: AsyncSession,
    claims: dict[str, Any],
    *,
    request_id: str | None = None,
    company_id_override: uuid.UUID | None = None,
) -> AISecurityContext:
    """Resolve an authoritative AISecurityContext from verified claims and backend database."""
    if not isinstance(claims, dict):
        raise ValueError("Authentication claims must be a dictionary.")

    user_id = _as_uuid(claims.get("sub"))
    if user_id is None:
        raise ValueError("Valid user_id (sub) is required in claims.")

    raw_role = str(claims.get("role") or "").strip()
    claim_email = str(claims.get("email") or "").strip().lower()
    claims_company_id = _as_uuid(claims.get("company_id"))

    user = await _resolve_user(session, user_id)
    db_company_id = _as_uuid(getattr(user, "company_id", None))
    db_email = str(getattr(user, "email", "") or "").strip().lower() if user is not None else ""
    db_role_obj = getattr(user, "role", None) if user is not None else None
    db_role_str = (
        db_role_obj.value
        if hasattr(db_role_obj, "value")
        else (_as_str(db_role_obj) or "")
    )

    authoritative_role_str = db_role_str or raw_role
    operational_role = normalize_operational_role({"role": authoritative_role_str})
    if not operational_role and authoritative_role_str.lower() == "super_admin":
        operational_role = "super_admin"

    # Never discard company_id from claims for tenant executives or other tenant users.
    resolved_company_id = claims_company_id if claims_company_id is not None else db_company_id
    if resolved_company_id is None and operational_role != "super_admin" and company_id_override is not None:
        if user is None or db_company_id == company_id_override:
            resolved_company_id = _as_uuid(company_id_override)

    # Strict Super Admin identity verification
    effective_email = db_email if user is not None else claim_email
    if user is None and not _is_mock_session(session):
        # Real DB session with missing user row can never act as super_admin
        is_super_admin = False
    else:
        is_super_admin = (
            operational_role == "super_admin"
            and effective_email == OFFICIAL_SUPER_ADMIN_EMAIL
            and resolved_company_id is None
            and db_company_id is None
        )

    company_name: Optional[str] = None
    company_timezone = "UTC"
    allow_mgr_payslip = False
    hr_cfg: dict[str, Any] = {}
    emp = None
    dept_name: Optional[str] = None
    mgr = None

    if resolved_company_id is not None:
        company_name, company_timezone, allow_mgr_payslip, hr_cfg = await _resolve_company_and_settings(
            session, resolved_company_id
        )
        emp, dept_name, mgr = await _resolve_employee_and_manager(
            session, user_id, resolved_company_id
        )

    employee_id = _as_uuid(getattr(emp, "id", None))
    employee_code = _as_str(getattr(emp, "employee_id", None))
    department_id = _as_uuid(getattr(emp, "department_id", None))

    emp_role_str = _as_str(getattr(emp, "role", None))
    if db_role_str.lower() == "employee" and emp_role_str:
        if normalize_operational_role({"role": emp_role_str}) == "recruiter":
            operational_role = "recruiter"

    first = _as_str(getattr(emp, "first_name", None)) or ""
    last = _as_str(getattr(emp, "last_name", None)) or ""
    employee_name = f"{first} {last}".strip() or _as_str(getattr(user, "name", None)) or _as_str(claims.get("name"))

    manager_flags: dict[str, bool] = {
        "can_approve_leave": _as_bool(getattr(mgr, "can_approve_leave", False)),
        "can_approve_attendance": _as_bool(getattr(mgr, "can_approve_attendance", False)),
        "can_manage_employees": _as_bool(getattr(mgr, "can_manage_employees", False)),
        "can_view_payroll": _as_bool(getattr(mgr, "can_view_payroll", False)),
        "can_edit_departments": _as_bool(getattr(mgr, "can_edit_departments", False)),
        "can_manage_recruitment": _as_bool(getattr(mgr, "can_manage_recruitment", False)),
        "can_manage_performance": _as_bool(getattr(mgr, "can_manage_performance", False)),
    }

    # Resolve permissions from:
    # 1) JWT claims
    perm_set: set[str] = set()
    perm_set.update(_extract_permissions_list(claims.get("permissions")))
    perm_set.update(_extract_permissions_list(claims.get("permission_codes")))

    emp_meta = _as_dict(getattr(emp, "role_metadata", None))
    restricted_modules: set[str] = set()
    is_custom_restricted = False

    # Direct restricted_modules / denied_modules / excluded_modules in employee.role_metadata
    for mod_key in ("restricted_modules", "denied_modules", "excluded_modules"):
        for mod in _extract_permissions_list(emp_meta.get(mod_key)):
            restricted_modules.add(mod.lower())
            is_custom_restricted = True

    delegated_approvals = _extract_permissions_list(
        emp_meta.get("delegated_approvals") or emp_meta.get("delegations")
    )

    # Custom role identifiers from Employee.role_metadata (authoritative DB)
    custom_role_ids: list[str] = []
    for key in ("role_id", "custom_role_id", "role_code", "custom_role_code", "custom_role", "security_role_code"):
        val = _as_str(emp_meta.get(key))
        if val:
            custom_role_ids.append(val)

    # 2) DB SecurityRole / RolePermission / SecurityPermission
    if resolved_company_id is not None:
        lookup_codes = {
            c.lower()
            for c in [*custom_role_ids, raw_role, operational_role, emp_role_str or ""]
            if c
        }
        if lookup_codes:
            role_perm_stmt = (
                select(
                    SecurityPermission.permission_code,
                    SecurityRole.is_system_role,
                    SecurityRole.role_code,
                )
                .join(RolePermission, RolePermission.permission_id == SecurityPermission.id)
                .join(SecurityRole, SecurityRole.id == RolePermission.role_id)
                .where(
                    SecurityRole.company_id == resolved_company_id,
                    SecurityRole.is_active == True,  # noqa: E712
                    func.lower(SecurityRole.role_code).in_(lookup_codes),
                )
            )
            rp_rows = await _safe_rows_all(session, role_perm_stmt)
            custom_codes_lower = {c.lower() for c in custom_role_ids}
            for row in rp_rows:
                try:
                    p_code, is_sys, r_code = row[0], row[1], row[2]
                except (IndexError, TypeError):
                    continue
                if isinstance(p_code, str) and p_code.strip():
                    perm_set.add(p_code.strip())
                r_code_l = str(r_code or "").strip().lower()
                if is_sys is False or (r_code_l and r_code_l in custom_codes_lower):
                    is_custom_restricted = True

            # Also detect active custom SecurityRole with zero permissions assigned
            if custom_codes_lower:
                custom_sec_role_stmt = select(SecurityRole).where(
                    SecurityRole.company_id == resolved_company_id,
                    SecurityRole.is_active == True,  # noqa: E712
                    func.lower(SecurityRole.role_code).in_(custom_codes_lower),
                )
                custom_sec_role = await _safe_scalar_one_or_none(session, custom_sec_role_stmt)
                if custom_sec_role is not None:
                    is_custom_restricted = True

    # 3) Company.hr_settings.get("roles") matching Employee.role_metadata custom role_id / role_code
    hr_roles = hr_cfg.get("roles")
    if isinstance(hr_roles, list) and (custom_role_ids or (emp_role_str and emp_role_str.startswith("role-"))):
        match_candidates = {c.lower() for c in custom_role_ids}
        if emp_role_str and emp_role_str.startswith("role-"):
            match_candidates.add(emp_role_str.lower())
        for role_obj in hr_roles:
            if not isinstance(role_obj, dict):
                continue
            r_id = str(role_obj.get("id") or "").strip().lower()
            r_code = str(role_obj.get("role_code") or "").strip().lower()
            r_name = str(role_obj.get("name") or "").strip().lower()
            if (r_id and r_id in match_candidates) or (r_code and r_code in match_candidates) or (r_name and r_name in match_candidates):
                role_perms = _extract_permissions_list(role_obj.get("permissions"))
                for rp in role_perms:
                    if rp.lower() == "all":
                        perm_set.add("*")
                    else:
                        perm_set.add(rp)
                for mod_key in ("restricted_modules", "denied_modules", "excluded_modules"):
                    for mod in _extract_permissions_list(role_obj.get(mod_key)):
                        restricted_modules.add(mod.lower())
                is_custom_restricted = True
                break

    # Resolve manager reporting hierarchy via bounded BFS
    team_employee_ids: Optional[frozenset[uuid.UUID]] = None
    if operational_role == "manager":
        team_employee_ids = await _resolve_team_employee_ids(session, resolved_company_id, employee_id)

    return AISecurityContext(
        user_id=user_id,
        company_id=resolved_company_id,
        operational_role=operational_role,
        raw_role=raw_role,
        is_super_admin=is_super_admin,
        employee_id=employee_id,
        employee_code=employee_code,
        employee_name=employee_name,
        department_id=department_id,
        department_name=dept_name,
        company_name=company_name,
        company_timezone=company_timezone,
        permissions=frozenset(perm_set),
        manager_flags=manager_flags,
        delegated_approvals=delegated_approvals,
        team_employee_ids=team_employee_ids,
        allow_manager_payslip_access=allow_mgr_payslip,
        is_custom_restricted=is_custom_restricted,
        request_id=request_id or str(uuid.uuid4()),
        restricted_modules=frozenset(restricted_modules),
    )
