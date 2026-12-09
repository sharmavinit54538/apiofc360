"""Strict 4-role Attendance RBAC unit tests."""
import pytest
from fastapi import HTTPException

from app.attendance.services.access_scope import (
    ALLOWED_ATTENDANCE_ROLES,
    HR_ROLES,
    require_attendance_hr_admin,
    require_attendance_it_admin,
    require_attendance_manager_or_hr,
    require_attendance_role,
)


def _claims(role: str) -> dict:
    return {
        "sub": "00000000-0000-0000-0000-000000000001",
        "company_id": "00000000-0000-0000-0000-000000000002",
        "role": role,
    }


def test_allowed_attendance_roles_strictly_four():
    assert ALLOWED_ATTENDANCE_ROLES == frozenset({"employee", "manager", "hr_admin", "it_admin"})
    assert HR_ROLES == frozenset({"hr_admin"})


@pytest.mark.parametrize("role", ["employee", "manager", "hr_admin", "it_admin"])
def test_require_attendance_role_allows_four_roles(role: str):
    claims = _claims(role)
    assert require_attendance_role(claims) == claims


@pytest.mark.parametrize(
    "role",
    [
        "super_admin",
        "organization_owner",
        "org_owner",
        "admin",
        "company_admin",
        "executive",
        "intern",
        "unknown_role",
        "",
    ],
)
def test_require_attendance_role_rejects_unsupported_roles(role: str):
    with pytest.raises(HTTPException) as exc_info:
        require_attendance_role(_claims(role))
    assert exc_info.value.status_code == 403


def test_require_attendance_hr_admin_strict():
    assert require_attendance_hr_admin(_claims("hr_admin"))["role"] == "hr_admin"
    for denied in ("it_admin", "manager", "employee", "admin", "company_admin", "org_owner", "super_admin"):
        with pytest.raises(HTTPException) as exc_info:
            require_attendance_hr_admin(_claims(denied))
        assert exc_info.value.status_code == 403


def test_require_attendance_manager_or_hr_strict():
    assert require_attendance_manager_or_hr(_claims("hr_admin"))["role"] == "hr_admin"
    assert require_attendance_manager_or_hr(_claims("manager"))["role"] == "manager"
    for denied in ("it_admin", "employee", "executive", "admin", "org_owner", "super_admin"):
        with pytest.raises(HTTPException) as exc_info:
            require_attendance_manager_or_hr(_claims(denied))
        assert exc_info.value.status_code == 403


def test_require_attendance_it_admin_strict():
    assert require_attendance_it_admin(_claims("it_admin"))["role"] == "it_admin"
    for denied in ("hr_admin", "manager", "employee", "admin", "super_admin"):
        with pytest.raises(HTTPException) as exc_info:
            require_attendance_it_admin(_claims(denied))
        assert exc_info.value.status_code == 403
