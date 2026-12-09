"""Tenant-scoped company configuration and master-data reference validator for Recruitment."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import status
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.office_location import OfficeLocation
from app.core.exceptions import AppException
from app.models.company import Branch, Company
from app.models.core_modules import EmploymentType
from app.models.department import Department
from app.models.manager import Manager
from app.models.onboarding import Designation
from app.models.user import User, UserRole
from app.services.company_branding_storage import branding_file, branding_reference


_ALLOWED_HIRING_ROLES = {
    UserRole.HR_ADMIN.value,
    UserRole.IT_ADMIN.value,
    UserRole.MANAGER.value,
    UserRole.RECRUITER.value,
    UserRole.EXECUTIVE.value,
}

_CANONICAL_EMPLOYMENT_TYPES: list[dict[str, str]] = [
    {"code": "FULL_TIME", "name": "Full-time"},
    {"code": "PART_TIME", "name": "Part-time"},
    {"code": "CONTRACT", "name": "Contract"},
    {"code": "INTERNSHIP", "name": "Internship"},
    {"code": "FIXED_TERM", "name": "Fixed-term"},
]


def _normalize_emp_type_code(raw: str | None) -> str:
    if not raw:
        return ""
    norm = raw.strip().upper().replace("-", "_").replace(" ", "_")
    alias = {"FULLTIME": "FULL_TIME", "PARTTIME": "PART_TIME", "FIXEDTERM": "FIXED_TERM", "INTERN": "INTERNSHIP"}
    return alias.get(norm, norm)


async def get_authorized_company_config(
    db: AsyncSession,
    company_id: uuid.UUID,
) -> dict[str, Any]:
    """Load real organization configuration and master data strictly for one tenant."""
    company = (
        await db.execute(select(Company).where(Company.id == company_id))
    ).scalar_one_or_none()
    if not company:
        raise AppException(
            message="Organization configuration not found for this tenant.",
            code="COMPANY_CONFIG_MISSING",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    profile = company.company_profile if isinstance(company.company_profile, dict) else {}
    hr_cfg = company.hr_settings if isinstance(company.hr_settings, dict) else {}

    company_name = (company.brand_display_name or company.name or "").strip()
    about = (
        str(
            profile.get("about")
            or profile.get("description")
            or profile.get("company_overview")
            or profile.get("summary")
            or ""
        ).strip()
        or None
    )
    industry = str(profile.get("industry") or "").strip() or None
    website = str(profile.get("website") or "").strip() or None
    hq_parts = [str(profile.get(k) or "").strip() for k in ("city", "state", "country")]
    headquarters = ", ".join(p for p in hq_parts if p) or None

    logo_ref = company.brand_logo_url or branding_reference(profile, "logo")
    logo_path = branding_file(logo_ref, "logo") if logo_ref else None
    logo_url = "/api/v1/files/company-branding/logo" if (logo_path and logo_path.is_file()) else None

    office_rows = (
        await db.execute(
            select(OfficeLocation)
            .where(OfficeLocation.company_id == company_id, OfficeLocation.is_active == True)  # noqa: E712
            .order_by(OfficeLocation.name.asc())
        )
    ).scalars().all()

    branch_rows = (
        await db.execute(
            select(Branch)
            .where(Branch.company_id == company_id, Branch.is_active == True)  # noqa: E712
            .order_by(Branch.name.asc())
        )
    ).scalars().all()

    dept_rows = (
        await db.execute(
            select(Department)
            .where(Department.company_id == company_id, Department.is_deleted == False)  # noqa: E712
            .order_by(Department.department_name.asc())
        )
    ).scalars().all()

    desig_rows = (
        await db.execute(
            select(Designation)
            .where(Designation.company_id == company_id)
            .order_by(Designation.name.asc())
        )
    ).scalars().all()

    emp_type_rows = (
        await db.execute(
            select(EmploymentType)
            .where(EmploymentType.company_id == company_id, EmploymentType.is_active == True)  # noqa: E712
            .order_by(EmploymentType.name.asc())
        )
    ).scalars().all()

    manager_rows = (
        await db.execute(
            select(Manager).where(
                Manager.company_id == company_id,
                Manager.is_deleted == False,  # noqa: E712
            )
        )
    ).scalars().all()

    user_rows = (
        await db.execute(
            select(User).where(
                User.company_id == company_id,
                User.is_deleted == False,  # noqa: E712
                User.is_active == True,  # noqa: E712
            )
        )
    ).scalars().all()

    users_by_id: dict[uuid.UUID, User] = {u.id: u for u in user_rows}
    hiring_managers_map: dict[str, dict[str, Any]] = {}

    for mgr in manager_rows:
        if not mgr.is_active or not mgr.user_id:
            continue
        linked_user = users_by_id.get(mgr.user_id)
        if linked_user:
            role_val = linked_user.role.value if hasattr(linked_user.role, "value") else str(linked_user.role).lower()
            if role_val == UserRole.SUPER_ADMIN.value:
                continue
        full_name = f"{mgr.first_name} {mgr.last_name}".strip()
        hiring_managers_map[str(mgr.user_id)] = {
            "id": str(mgr.user_id),
            "manager_id": str(mgr.id),
            "name": full_name or (linked_user.name if linked_user else ""),
            "email": linked_user.email if linked_user else (mgr.company_email or mgr.personal_email),
            "role": mgr.role,
            "department": mgr.department,
            "designation": mgr.designation,
            "location": mgr.work_location or mgr.branch,
        }

    for usr in user_rows:
        role_val = usr.role.value if hasattr(usr.role, "value") else str(usr.role).lower()
        if role_val == UserRole.SUPER_ADMIN.value or role_val not in _ALLOWED_HIRING_ROLES:
            continue
        uid_str = str(usr.id)
        if uid_str not in hiring_managers_map:
            hiring_managers_map[uid_str] = {
                "id": uid_str,
                "manager_id": None,
                "name": usr.name,
                "email": usr.email,
                "role": role_val,
                "department": None,
                "designation": None,
                "location": None,
            }

    office_locations: list[dict[str, Any]] = []
    seen_labels: set[str] = set()
    for loc in office_rows:
        label = loc.name.strip()
        if loc.branch and loc.branch.strip() and loc.branch.strip().lower() not in label.lower():
            label = f"{loc.name.strip()} ({loc.branch.strip()})"
        seen_labels.add(label.lower())
        office_locations.append(
            {
                "id": str(loc.id),
                "name": loc.name,
                "branch": loc.branch,
                "address": None,
                "timezone": loc.timezone,
                "label": label,
                "source": "office_location",
            }
        )

    branches: list[dict[str, Any]] = []
    for br in branch_rows:
        label = br.name.strip()
        if br.address and br.address.strip() and br.address.strip().lower() not in label.lower():
            label = f"{br.name.strip()} - {br.address.strip()}"
        branches.append(
            {
                "id": str(br.id),
                "name": br.name,
                "code": br.code,
                "address": br.address,
                "timezone": br.timezone,
                "label": label,
            }
        )
        if br.name.strip().lower() not in seen_labels:
            seen_labels.add(br.name.strip().lower())
            office_locations.append(
                {
                    "id": str(br.id),
                    "name": br.name,
                    "branch": br.name,
                    "address": br.address,
                    "timezone": br.timezone,
                    "label": br.name.strip(),
                    "source": "branch",
                }
            )

    employment_types: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    for et in emp_type_rows:
        code = _normalize_emp_type_code(et.code or et.name)
        if not code or code in seen_codes:
            continue
        seen_codes.add(code)
        employment_types.append({"id": str(et.id), "code": code, "name": et.name, "custom": True})
    for default_et in _CANONICAL_EMPLOYMENT_TYPES:
        if default_et["code"] not in seen_codes:
            employment_types.append({"id": None, **default_et, "custom": False})

    missing_fields: list[str] = []
    if not company_name:
        missing_fields.append("company_name")
    if not office_locations and not branches:
        missing_fields.append("office_locations")
    if not dept_rows:
        missing_fields.append("departments")

    return {
        "company": {
            "id": str(company.id),
            "name": company_name,
            "industry": industry,
            "website": website,
            "about": about,
            "headquarters": headquarters,
            "logo_url": logo_url,
            "approved_benefits": [
                str(b).strip()
                for b in (hr_cfg.get("approved_benefits") or profile.get("approved_benefits") or [])
                if str(b).strip()
            ],
        },
        "config_complete": len(missing_fields) == 0,
        "missing_fields": missing_fields,
        "office_locations": office_locations,
        "branches": branches,
        "departments": [
            {
                "id": str(d.id),
                "name": d.department_name,
                "code": d.department_code,
                "location": d.location,
                "branch_id": str(d.branch_id) if d.branch_id else None,
            }
            for d in dept_rows
        ],
        "designations": [
            {"id": str(dg.id), "name": dg.name, "description": dg.description}
            for dg in desig_rows
        ],
        "hiring_managers": sorted(
            hiring_managers_map.values(),
            key=lambda item: (item["name"] or item["email"] or "").lower(),
        ),
        "employment_types": employment_types,
    }


async def validate_and_resolve_recruitment_refs(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    department: str | None = None,
    department_id: uuid.UUID | None = None,
    designation: str | None = None,
    designation_id: uuid.UUID | None = None,
    office_location_id: uuid.UUID | None = None,
    branch_id: uuid.UUID | None = None,
    location: str | None = None,
    work_mode: str | None = None,
    hiring_manager_id: uuid.UUID | None = None,
    employment_type: str | None = None,
    require_location: bool = True,
) -> dict[str, Any]:
    """Validate foreign keys and resolve canonical organization values within caller's tenant."""
    resolved_department_id: uuid.UUID | None = department_id
    resolved_department: str | None = department.strip() if isinstance(department, str) and department.strip() else None

    if department_id is not None:
        dept = (
            await db.execute(
                select(Department).where(
                    Department.id == department_id,
                    Department.company_id == company_id,
                    Department.is_deleted == False,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if not dept:
            raise AppException(
                message="Selected department was not found in your organization.",
                code="INVALID_DEPARTMENT",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        resolved_department = dept.department_name
        resolved_department_id = dept.id
    elif resolved_department:
        dept = (
            await db.execute(
                select(Department).where(
                    Department.company_id == company_id,
                    Department.is_deleted == False,  # noqa: E712
                    Department.department_name.ilike(resolved_department),
                )
            )
        ).scalar_one_or_none()
        if dept:
            resolved_department = dept.department_name
            resolved_department_id = dept.id

    resolved_designation_id: uuid.UUID | None = designation_id
    resolved_designation: str | None = designation.strip() if isinstance(designation, str) and designation.strip() else None
    if designation_id is not None:
        desig = (
            await db.execute(
                select(Designation).where(
                    Designation.id == designation_id,
                    Designation.company_id == company_id,
                )
            )
        ).scalar_one_or_none()
        if not desig:
            raise AppException(
                message="Selected designation was not found in your organization.",
                code="INVALID_DESIGNATION",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        resolved_designation = desig.name
        resolved_designation_id = desig.id
    elif resolved_designation:
        desig = (
            await db.execute(
                select(Designation).where(
                    Designation.company_id == company_id,
                    Designation.name.ilike(resolved_designation),
                )
            )
        ).scalar_one_or_none()
        if desig:
            resolved_designation = desig.name
            resolved_designation_id = desig.id

    resolved_office_location_id: uuid.UUID | None = None
    resolved_branch_id: uuid.UUID | None = None
    resolved_location: str | None = location.strip() if isinstance(location, str) and location.strip() else None

    if office_location_id is not None:
        office = (
            await db.execute(
                select(OfficeLocation).where(
                    OfficeLocation.id == office_location_id,
                    OfficeLocation.company_id == company_id,
                    OfficeLocation.is_active == True,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if not office:
            # Allow frontend unified location dropdown to pass a Branch ID cleanly as office_location_id only if it's the caller's branch
            branch_fallback = (
                await db.execute(
                    select(Branch).where(
                        Branch.id == office_location_id,
                        Branch.company_id == company_id,
                        Branch.is_active == True,  # noqa: E712
                    )
                )
            ).scalar_one_or_none()
            if not branch_fallback:
                raise AppException(
                    message="Selected office location was not found in your organization.",
                    code="INVALID_OFFICE_LOCATION",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            resolved_branch_id = branch_fallback.id
            resolved_location = branch_fallback.name
        else:
            resolved_office_location_id = office.id
            resolved_location = (
                f"{office.name} ({office.branch})"
                if office.branch and office.branch.strip() and office.branch.strip().lower() not in office.name.lower()
                else office.name
            )

    if branch_id is not None:
        branch = (
            await db.execute(
                select(Branch).where(
                    Branch.id == branch_id,
                    Branch.company_id == company_id,
                    Branch.is_active == True,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if not branch:
            raise AppException(
                message="Selected branch was not found in your organization.",
                code="INVALID_BRANCH",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        resolved_branch_id = branch.id
        if not resolved_location:
            resolved_location = branch.name

    mode_clean = (work_mode or "").strip().lower()
    if not resolved_location:
        if mode_clean == "remote":
            resolved_location = "Remote"
        elif require_location:
            raise AppException(
                message="Company office location or work location is required.",
                code="LOCATION_REQUIRED",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

    resolved_hiring_manager_id: uuid.UUID | None = None
    if hiring_manager_id is not None:
        hm_user = (
            await db.execute(
                select(User).where(
                    User.id == hiring_manager_id,
                    User.company_id == company_id,
                    User.is_deleted == False,  # noqa: E712
                    User.is_active == True,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if hm_user:
            role_val = hm_user.role.value if hasattr(hm_user.role, "value") else str(hm_user.role).lower()
            if role_val == UserRole.SUPER_ADMIN.value:
                raise AppException(
                    message="Super Admin cannot be assigned as an operational hiring manager.",
                    code="INVALID_HIRING_MANAGER",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            resolved_hiring_manager_id = hm_user.id
        else:
            hm_mgr = (
                await db.execute(
                    select(Manager).where(
                        Manager.id == hiring_manager_id,
                        Manager.company_id == company_id,
                        Manager.is_deleted == False,  # noqa: E712
                    )
                )
            ).scalar_one_or_none()
            if not hm_mgr or not hm_mgr.is_active or not hm_mgr.user_id:
                raise AppException(
                    message="Selected hiring manager was not found in your organization.",
                    code="INVALID_HIRING_MANAGER",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            resolved_hiring_manager_id = hm_mgr.user_id

    resolved_emp_type: str | None = None
    if employment_type is not None:
        norm = _normalize_emp_type_code(employment_type)
        custom_et = (
            await db.execute(
                select(EmploymentType).where(
                    and_(
                        EmploymentType.company_id == company_id,
                        EmploymentType.is_active == True,  # noqa: E712
                        (
                            EmploymentType.code.ilike(employment_type.strip())
                            | EmploymentType.code.ilike(norm)
                            | EmploymentType.name.ilike(employment_type.strip())
                        ),
                    )
                )
            )
        ).scalar_one_or_none()
        if custom_et:
            resolved_emp_type = _normalize_emp_type_code(custom_et.code or custom_et.name)
        elif norm in {"FULL_TIME", "PART_TIME", "CONTRACT", "INTERNSHIP", "FIXED_TERM"}:
            resolved_emp_type = norm
        else:
            raise AppException(
                message=f"Unsupported employment type '{employment_type}'.",
                code="INVALID_EMPLOYMENT_TYPE",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

    return {
        "department": resolved_department,
        "department_id": resolved_department_id,
        "designation": resolved_designation,
        "designation_id": resolved_designation_id,
        "office_location_id": resolved_office_location_id,
        "branch_id": resolved_branch_id,
        "location": resolved_location,
        "hiring_manager_id": resolved_hiring_manager_id,
        "employment_type": resolved_emp_type,
    }
