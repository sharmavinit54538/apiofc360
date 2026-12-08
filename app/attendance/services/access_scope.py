"""Attendance-only authorization scope; never interpret an empty scope as all employees."""
import uuid
from fastapi import HTTPException
from sqlalchemy import select, or_
from app.core.rbac import reject_super_admin_operational_access
from app.models.employee import Employee

HR_ROLES = {"hr_admin", "hr_manager", "admin", "company_admin", "org_owner"}

async def attendance_scope(session, claims, *, organization_only=False):
    role = reject_super_admin_operational_access(claims)
    cid = uuid.UUID(str(claims["company_id"]))
    if role in HR_ROLES:
        return None
    if organization_only:
        raise HTTPException(403, "Organization attendance administration requires HR authorization")
    uid = uuid.UUID(str(claims["sub"]))
    own = (await session.execute(select(Employee.id).where(
        Employee.company_id == cid, Employee.user_id == uid, Employee.is_deleted.is_(False)
    ))).scalar_one_or_none()
    if own is None:
        return []
    if role == "manager":
        rows = await session.execute(select(Employee.id).where(
            Employee.company_id == cid, Employee.is_deleted.is_(False),
            or_(Employee.manager_id == own, Employee.reporting_manager_id == own)))
        return list(rows.scalars().all())
    return [own]
