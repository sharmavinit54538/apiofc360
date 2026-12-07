"""API routes for Leave Policy Assignment Management."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status

from app.core.exceptions import AppException, BadRequestException, ConflictException, NotFoundException
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.models.leave_policy_assignment import EmployeeLeavePolicyAssignment, LeavePolicyAssignmentRule
from app.schemas.auth import APIResponse
from app.schemas.onboarding import LeavePolicyResponse
from app.services.leave_policy_assignment_service import LeavePolicyAssignmentService
from app.services.leave_policy_version_service import LeavePolicyVersionService, EmployeeLeavePolicyHistoryService

router = APIRouter(prefix="/leave-policy-assignments", tags=["Leave Policy Assignments"])


def _resolve_company_id(claims: dict) -> uuid.UUID:
    """Resolve caller's company UUID or reject with 403 (excludes Super Admin)."""
    role = str(claims.get("role") or "").strip().lower()
    if role == "super_admin":
        raise AppException(
            message="Super Admin cannot access tenant leave policy operations.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    cid_raw = claims.get("company_id")
    if not cid_raw:
        raise AppException(
            message="Your account is not associated with an active company context.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    try:
        return uuid.UUID(str(cid_raw))
    except (ValueError, TypeError):
        raise AppException(
            message="Invalid company association.",
            status_code=status.HTTP_403_FORBIDDEN,
        )


async def _require_hr_admin(claims: dict) -> None:
    """Require HR Admin role."""
    role = str(claims.get("role") or "").strip().lower()
    if role != "hr_admin":
        raise AppException(message="Access denied. HR Admin only.", status_code=status.HTTP_403_FORBIDDEN)


# ==============================================================================
# Assignment Rules (Company-level)
# ==============================================================================

@router.post(
    "/rules",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Create leave policy assignment rule",
)
async def create_assignment_rule(
    leave_policy_id: uuid.UUID,
    department: Optional[str] = Query(None),
    designation: Optional[str] = Query(None),
    employment_type: Optional[str] = Query(None),
    work_location: Optional[str] = Query(None),
    branch_id: Optional[uuid.UUID] = Query(None),
    priority: int = Query(0),
    effective_from: Optional[date] = Query(None),
    effective_to: Optional[date] = Query(None),
    claims: dict = Depends(get_current_user_claims),
    db: any = Depends(get_db_session),
) -> APIResponse[dict]:
    """Create a new leave policy assignment rule."""
    await _require_hr_admin(claims)
    company_id = _resolve_company_id(claims)
    user_id = uuid.UUID(str(claims["sub"]))

    service = LeavePolicyAssignmentService(db)
    rule = await service.create_assignment_rule(
        company_id=company_id,
        leave_policy_id=leave_policy_id,
        department=department,
        designation=designation,
        employment_type=employment_type,
        work_location=work_location,
        branch_id=branch_id,
        priority=priority,
        effective_from=effective_from,
        effective_to=effective_to,
    )
    await db.commit()
    
    return APIResponse[dict](
        success=True,
        message="Assignment rule created successfully.",
        data={
            "id": str(rule.id),
            "company_id": str(rule.company_id),
            "leave_policy_id": str(rule.leave_policy_id),
            "department": rule.department,
            "designation": rule.designation,
            "employment_type": rule.employment_type,
            "work_location": rule.work_location,
            "branch_id": str(rule.branch_id) if rule.branch_id else None,
            "priority": rule.priority,
            "effective_from": rule.effective_from.isoformat() if rule.effective_from else None,
            "effective_to": rule.effective_to.isoformat() if rule.effective_to else None,
            "is_active": rule.is_active,
        },
    )


@router.get(
    "/rules",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[dict]],
    summary="List all assignment rules for company",
)
async def list_assignment_rules(
    claims: dict = Depends(get_current_user_claims),
    db: any = Depends(get_db_session),
) -> APIResponse[list[dict]]:
    """List all assignment rules for the caller's company."""
    await _require_hr_admin(claims)
    company_id = _resolve_company_id(claims)

    service = LeavePolicyAssignmentService(db)
    rules = await service.get_company_assignment_rules(company_id)
    
    return APIResponse[list[dict]](
        success=True,
        message="Assignment rules retrieved.",
        data=[
            {
                "id": str(rule.id),
                "leave_policy_id": str(rule.leave_policy_id),
                "department": rule.department,
                "designation": rule.designation,
                "employment_type": rule.employment_type,
                "work_location": rule.work_location,
                "branch_id": str(rule.branch_id) if rule.branch_id else None,
                "priority": rule.priority,
                "effective_from": rule.effective_from.isoformat() if rule.effective_from else None,
                "effective_to": rule.effective_to.isoformat() if rule.effective_to else None,
                "is_active": rule.is_active,
                "created_at": rule.created_at.isoformat() if rule.created_at else None,
            }
            for rule in rules
        ],
    )


@router.put(
    "/rules/{rule_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Update assignment rule",
)
async def update_assignment_rule(
    rule_id: uuid.UUID,
    department: Optional[str] = Query(None),
    designation: Optional[str] = Query(None),
    employment_type: Optional[str] = Query(None),
    work_location: Optional[str] = Query(None),
    branch_id: Optional[uuid.UUID] = Query(None),
    priority: Optional[int] = Query(None),
    effective_from: Optional[date] = Query(None),
    effective_to: Optional[date] = Query(None),
    is_active: Optional[bool] = Query(None),
    claims: dict = Depends(get_current_user_claims),
    db: any = Depends(get_db_session),
) -> APIResponse[dict]:
    """Update an assignment rule."""
    await _require_hr_admin(claims)
    company_id = _resolve_company_id(claims)

    updates = {}
    if department is not None:
        updates["department"] = department
    if designation is not None:
        updates["designation"] = designation
    if employment_type is not None:
        updates["employment_type"] = employment_type
    if work_location is not None:
        updates["work_location"] = work_location
    if branch_id is not None:
        updates["branch_id"] = branch_id
    if priority is not None:
        updates["priority"] = priority
    if effective_from is not None:
        updates["effective_from"] = effective_from
    if effective_to is not None:
        updates["effective_to"] = effective_to
    if is_active is not None:
        updates["is_active"] = is_active

    if not updates:
        raise BadRequestException(message="No updates provided.")

    service = LeavePolicyAssignmentService(db)
    rule = await service.update_assignment_rule(rule_id, company_id, updates)
    await db.commit()
    
    return APIResponse[dict](
        success=True,
        message="Assignment rule updated successfully.",
        data={
            "id": str(rule.id),
            "leave_policy_id": str(rule.leave_policy_id),
            "department": rule.department,
            "designation": rule.designation,
            "employment_type": rule.employment_type,
            "work_location": rule.work_location,
            "branch_id": str(rule.branch_id) if rule.branch_id else None,
            "priority": rule.priority,
            "effective_from": rule.effective_from.isoformat() if rule.effective_from else None,
            "effective_to": rule.effective_to.isoformat() if rule.effective_to else None,
            "is_active": rule.is_active,
        },
    )


@router.delete(
    "/rules/{rule_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Delete assignment rule",
)
async def delete_assignment_rule(
    rule_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: any = Depends(get_db_session),
) -> APIResponse[dict]:
    """Delete an assignment rule."""
    await _require_hr_admin(claims)
    company_id = _resolve_company_id(claims)

    service = LeavePolicyAssignmentService(db)
    await service.delete_assignment_rule(rule_id, company_id)
    await db.commit()
    
    return APIResponse[dict](
        success=True,
        message="Assignment rule deleted successfully.",
        data={"deleted": True},
    )


# ==============================================================================
# Employee Policy Assignments
# ==============================================================================

@router.post(
    "/employees/{employee_id}/assign",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Manually assign leave policy to employee",
)
async def assign_policy_to_employee(
    employee_id: uuid.UUID,
    leave_policy_id: uuid.UUID,
    allocated_days: Optional[Decimal] = Query(None),
    effective_from: Optional[date] = Query(None),
    effective_to: Optional[date] = Query(None),
    reason: Optional[str] = Query(None),
    claims: dict = Depends(get_current_user_claims),
    db: any = Depends(get_db_session),
) -> APIResponse[dict]:
    """Manually assign a leave policy to an employee (HR Admin action)."""
    await _require_hr_admin(claims)
    company_id = _resolve_company_id(claims)
    user_id = uuid.UUID(str(claims["sub"]))

    service = LeavePolicyAssignmentService(db)
    assignment = await service.assign_policy_manually(
        employee_id=employee_id,
        leave_policy_id=leave_policy_id,
        allocated_days=allocated_days,
        effective_from=effective_from,
        effective_to=effective_to,
        assigned_by=user_id,
        reason=reason,
    )
    await db.commit()
    
    return APIResponse[dict](
        success=True,
        message="Leave policy assigned to employee successfully.",
        data={
            "id": str(assignment.id),
            "employee_id": str(assignment.employee_id),
            "leave_policy_id": str(assignment.leave_policy_id),
            "allocated_days": float(assignment.allocated_days),
            "effective_from": assignment.effective_from.isoformat() if assignment.effective_from else None,
            "effective_to": assignment.effective_to.isoformat() if assignment.effective_to else None,
            "is_manual_override": assignment.is_manual_override,
        },
    )


@router.get(
    "/employees/{employee_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[dict]],
    summary="Get employee's leave policy assignments",
)
async def get_employee_assignments(
    employee_id: uuid.UUID,
    target_date: Optional[date] = Query(None),
    claims: dict = Depends(get_current_user_claims),
    db: any = Depends(get_db_session),
) -> APIResponse[list[dict]]:
    """Get all leave policy assignments for an employee."""
    role = str(claims.get("role") or "").strip().lower()
    company_id = _resolve_company_id(claims)
    
    # Check permissions: HR Admin can view any, managers can view direct reports, employees can view own
    if role == "employee":
        user_id = uuid.UUID(str(claims["sub"]))
        # Verify this is the employee's own record
        from app.repositories.leave_repository import LeaveRepository
        employee = await LeaveRepository(db).get_employee_by_user_id(user_id)
        if not employee or employee.id != employee_id:
            raise AppException(message="Access denied.", status_code=status.HTTP_403_FORBIDDEN)
    elif role == "manager":
        user_id = uuid.UUID(str(claims["sub"]))
        from app.repositories.leave_repository import LeaveRepository
        manager_emp_id = await LeaveRepository(db).get_employee_id_by_user_id(user_id)
        target_emp = await LeaveRepository(db).get_employee_by_id(employee_id)
        if not target_emp or target_emp.company_id != company_id:
            raise NotFoundException(message="Employee not found.")
        if target_emp.reporting_manager_id != manager_emp_id and target_emp.manager_id != manager_emp_id:
            raise AppException(message="You can only view direct reports' assignments.", status_code=403)
    elif role != "hr_admin":
        raise AppException(message="Access denied.", status_code=status.HTTP_403_FORBIDDEN)

    service = LeavePolicyAssignmentService(db)
    assignments = await service.get_employee_assignments(employee_id, target_date)
    
    return APIResponse[list[dict]](
        success=True,
        message="Employee leave policy assignments retrieved.",
        data=[
            {
                "id": str(a.id),
                "leave_policy_id": str(a.leave_policy_id),
                "allocated_days": float(a.allocated_days),
                "assignment_reason": a.assignment_reason,
                "is_manual_override": a.is_manual_override,
                "effective_from": a.effective_from.isoformat() if a.effective_from else None,
                "effective_to": a.effective_to.isoformat() if a.effective_to else None,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in assignments
        ],
    )


@router.post(
    "/employees/{employee_id}/auto-assign",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[dict]],
    summary="Trigger auto-assignment of policies for employee",
)
async def auto_assign_policies(
    employee_id: uuid.UUID,
    target_date: Optional[date] = Query(None),
    claims: dict = Depends(get_current_user_claims),
    db: any = Depends(get_db_session),
) -> APIResponse[list[dict]]:
    """Manually trigger auto-assignment of applicable leave policies for an employee."""
    await _require_hr_admin(claims)
    company_id = _resolve_company_id(claims)

    service = LeavePolicyAssignmentService(db)
    assignments = await service.auto_assign_policies_for_employee(employee_id, target_date)
    await db.commit()
    
    return APIResponse[list[dict]](
        success=True,
        message="Auto-assignment completed.",
        data=[
            {
                "id": str(a.id),
                "leave_policy_id": str(a.leave_policy_id),
                "allocated_days": float(a.allocated_days),
                "assignment_reason": a.assignment_reason,
                "is_manual_override": a.is_manual_override,
                "effective_from": a.effective_from.isoformat() if a.effective_from else None,
                "effective_to": a.effective_to.isoformat() if a.effective_to else None,
            }
            for a in assignments
        ],
    )


@router.delete(
    "/employees/assignments/{assignment_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Remove manual policy assignment from employee",
)
async def remove_employee_assignment(
    assignment_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: any = Depends(get_db_session),
) -> APIResponse[dict]:
    """Remove a manual policy assignment from an employee."""
    await _require_hr_admin(claims)
    company_id = _resolve_company_id(claims)

    service = LeavePolicyAssignmentService(db)
    await service.remove_employee_assignment(assignment_id, company_id)
    await db.commit()
    
    return APIResponse[dict](
        success=True,
        message="Employee leave policy assignment removed.",
        data={"deleted": True},
    )


# ==============================================================================
# Policy Version History
# ==============================================================================

@router.get(
    "/policies/{policy_id}/versions",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[dict]],
    summary="Get leave policy version history",
)
async def get_policy_versions(
    policy_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: any = Depends(get_db_session),
) -> APIResponse[list[dict]]:
    """Get all versions of a leave policy."""
    await _require_hr_admin(claims)
    company_id = _resolve_company_id(claims)

    service = LeavePolicyVersionService(db)
    versions = await service.get_policy_versions(policy_id)
    
    return APIResponse[list[dict]](
        success=True,
        message="Policy versions retrieved.",
        data=[
            {
                "id": str(v.id),
                "version_number": v.version_number,
                "name": v.name,
                "days_allowed": float(v.days_allowed),
                "leave_type": v.leave_type,
                "status": v.status,
                "auto_approve_enabled": v.auto_approve_enabled,
                "max_auto_approve_days": float(v.max_auto_approve_days),
                "min_advance_notice_days": v.min_advance_notice_days,
                "max_team_absent_pct": float(v.max_team_absent_pct),
                "check_holiday_roster_clash": v.check_holiday_roster_clash,
                "sandwich_rule_enabled": v.sandwich_rule_enabled,
                "changed_by": str(v.changed_by) if v.changed_by else None,
                "change_reason": v.change_reason,
                "effective_from": v.effective_from.isoformat() if v.effective_from else None,
                "effective_to": v.effective_to.isoformat() if v.effective_to else None,
                "created_at": v.created_at.isoformat() if v.created_at else None,
            }
            for v in versions
        ],
    )


@router.get(
    "/employees/{employee_id}/policy-history",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[dict]],
    summary="Get employee leave policy change history",
)
async def get_employee_policy_history(
    employee_id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: any = Depends(get_db_session),
) -> APIResponse[list[dict]]:
    """Get all leave policy changes for an employee."""
    role = str(claims.get("role") or "").strip().lower()
    company_id = _resolve_company_id(claims)
    
    # Check permissions
    if role == "employee":
        user_id = uuid.UUID(str(claims["sub"]))
        from app.repositories.leave_repository import LeaveRepository
        employee = await LeaveRepository(db).get_employee_by_user_id(user_id)
        if not employee or employee.id != employee_id:
            raise AppException(message="Access denied.", status_code=status.HTTP_403_FORBIDDEN)
    elif role == "manager":
        user_id = uuid.UUID(str(claims["sub"]))
        from app.repositories.leave_repository import LeaveRepository
        manager_emp_id = await LeaveRepository(db).get_employee_id_by_user_id(user_id)
        target_emp = await LeaveRepository(db).get_employee_by_id(employee_id)
        if not target_emp or target_emp.company_id != company_id:
            raise NotFoundException(message="Employee not found.")
        if target_emp.reporting_manager_id != manager_emp_id and target_emp.manager_id != manager_emp_id:
            raise AppException(message="You can only view direct reports' history.", status_code=403)
    elif role != "hr_admin":
        raise AppException(message="Access denied.", status_code=status.HTTP_403_FORBIDDEN)

    service = EmployeeLeavePolicyHistoryService(db)
    history = await service.get_employee_policy_history(employee_id)
    
    return APIResponse[list[dict]](
        success=True,
        message="Employee leave policy history retrieved.",
        data=[
            {
                "id": str(h.id),
                "leave_type": h.leave_type,
                "total_days": float(h.total_days),
                "used_days": float(h.used_days),
                "carry_forward": h.carry_forward,
                "change_type": h.change_type,
                "change_reason": h.change_reason,
                "related_leave_request_id": str(h.related_leave_request_id) if h.related_leave_request_id else None,
                "changed_by": str(h.changed_by) if h.changed_by else None,
                "created_at": h.created_at.isoformat() if h.created_at else None,
            }
            for h in history
        ],
    )
