"""API v2 router for the Enterprise Performance Management AI Engine."""

from __future__ import annotations

import logging
import uuid
from decimal import Decimal
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Optional, List, Dict, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status, Request
from pydantic import BaseModel, Field, validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, update, func, and_, or_
from sqlalchemy.orm import selectinload

from app.core.rbac import (
    require_employee_or_above,
    require_tenant_admin_or_manager,
    require_tenant_hr_admin,
    reject_super_admin_operational_access,
    normalize_operational_role,
)
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.schemas.auth import APIResponse
from app.services.performance_service import PerformanceService, PerformanceEnterpriseService
from app.models.performance import (
    PerformanceReview,
    PerformanceReviewCycle,
    EmployeePerformanceGoal,
    PerformanceFeedback,
    PerformanceReward,
    TrainingCourse,
    TrainingAssignment,
    PerformanceCycleV2,
    PerformanceReview360,
)
from app.models.employee import Employee
from app.models.user import User
from app.models.manager import Manager
from app.models.department import Department
from app.models.audit_log import AuditLog, create_audit_entry

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/performance",
    tags=["AI Performance Management v2"],
    dependencies=[Depends(require_employee_or_above)],
)


# Helper for safe UUID conversion
def safe_uuid(val: Any) -> uuid.UUID:
    try:
        if isinstance(val, uuid.UUID):
            return val
        return uuid.UUID(str(val))
    except (ValueError, TypeError):
        return uuid.uuid4()


def get_company_id(claims: dict) -> uuid.UUID:
    """Extract and validate company_id from claims."""
    value = claims.get("company_id")
    if not value:
        raise HTTPException(status_code=403, detail="Tenant claim is required.")
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=401, detail="Invalid tenant claim.") from exc


def get_user_id(claims: dict) -> uuid.UUID:
    """Extract and validate user_id from claims."""
    try:
        return uuid.UUID(str(claims["sub"]))
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=401, detail="Invalid actor claim.") from exc


async def get_employee_id_for_user(db: AsyncSession, user_id: uuid.UUID, company_id: uuid.UUID) -> Optional[uuid.UUID]:
    """Get employee ID for the authenticated user within the company."""
    stmt = select(Employee.id).where(
        Employee.user_id == user_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    res = await db.execute(stmt)
    return res.scalar_one_or_none()


async def validate_employee_access(
    db: AsyncSession,
    employee_id: uuid.UUID,
    company_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    caller_role: str,
) -> Employee:
    """Validate that the caller has access to the target employee."""
    # Get target employee
    stmt = select(Employee).where(
        Employee.id == employee_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    res = await db.execute(stmt)
    employee = res.scalar_one_or_none()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    # HR Admin and IT Admin have full access
    if caller_role in {"hr_admin", "it_admin", "executive"}:
        return employee

    # Check if caller is the employee themselves
    caller_employee_id = await get_employee_id_for_user(db, caller_user_id, company_id)
    if caller_employee_id == employee_id:
        return employee

    # Check if caller is the manager of the employee
    if caller_role == "manager":
        # Check via reporting_manager_id
        if employee.reporting_manager_id == caller_employee_id:
            return employee
        # Check via manager_id
        if employee.manager_id == caller_employee_id:
            return employee
        # Check via department manager
        if employee.department_id:
            dept_stmt = select(Department).where(
                Department.id == employee.department_id,
                Department.manager_id == caller_user_id,
                Department.is_deleted == False,
            )
            dept_res = await db.execute(dept_stmt)
            if dept_res.scalar_one_or_none():
                return employee
        # Check via Manager table
        mgr_stmt = select(Manager.id).where(
            Manager.user_id == caller_user_id,
            Manager.company_id == company_id,
            Manager.is_deleted == False,
        )
        mgr_res = await db.execute(mgr_stmt)
        manager_ids = {row[0] for row in mgr_res.all()}
        if employee.reporting_manager_id in manager_ids or employee.manager_id in manager_ids:
            return employee

    raise HTTPException(status_code=403, detail="Access denied: insufficient permissions for this employee")


async def validate_manager_access(
    db: AsyncSession,
    employee_id: uuid.UUID,
    company_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    caller_role: str,
) -> Employee:
    """Validate that the caller is a manager with access to the target employee."""
    if caller_role not in {"manager", "hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="Manager access required")
    return await validate_employee_access(db, employee_id, company_id, caller_user_id, caller_role)


# ---------------- Request Schemas ----------------
class CycleRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    start_date: date
    end_date: date

    @validator("end_date")
    def end_after_start(cls, v, values):
        if "start_date" in values and v <= values["start_date"]:
            raise ValueError("end_date must be after start_date")
        return v


class GoalRequest(BaseModel):
    employee_id: uuid.UUID
    title: str = Field(..., min_length=2, max_length=150)
    description: Optional[str] = None
    target_value: str = Field(default="100", max_length=100)
    due_date: date
    status: Literal["PENDING", "IN_PROGRESS", "ACHIEVED", "MISSED"] = "PENDING"


class GoalUpdateRequest(BaseModel):
    title: Optional[str] = Field(None, min_length=2, max_length=150)
    description: Optional[str] = None
    target_value: Optional[str] = Field(None, max_length=100)
    current_value: Optional[str] = Field(None, max_length=100)
    due_date: Optional[date] = None
    status: Optional[Literal["PENDING", "IN_PROGRESS", "ACHIEVED", "MISSED"]] = None


class ReviewInitRequest(BaseModel):
    cycle_id: uuid.UUID
    employee_id: uuid.UUID
    self_rating: Optional[Decimal] = Field(None, ge=0, le=5)
    reviewer_rating: Optional[Decimal] = Field(None, ge=0, le=5)
    feedback_360: Optional[dict] = None


class ReviewUpdateRequest(BaseModel):
    reviewer_rating: Optional[Decimal] = Field(None, ge=0, le=5)
    review_status: Optional[Literal["DRAFT", "SUBMITTED", "COMPLETED"]] = None
    manager_comments: Optional[str] = Field(None, max_length=5000)


class EvaluateRequest(BaseModel):
    model: Optional[str] = None


class BulkDeleteRequest(BaseModel):
    ids: List[str] = Field(..., min_items=1, max_items=100)


class BulkStatusRequest(BaseModel):
    ids: List[str] = Field(..., min_items=1, max_items=100)
    status: Literal["DRAFT", "SUBMITTED", "COMPLETED", "CANCELLED"]


# Enterprise Batch 6 Schemas
class EnterpriseCycleRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    start_date: date
    end_date: date
    bell_curve_targets: Optional[Dict[str, float]] = None

    @validator("end_date")
    def end_after_start(cls, v, values):
        if "start_date" in values and v <= values["start_date"]:
            raise ValueError("end_date must be after start_date")
        return v

    @validator("bell_curve_targets")
    def validate_targets(cls, v):
        if v is not None:
            if not v or any(str(key) not in {"1", "2", "3", "4", "5"} for key in v):
                raise ValueError("Bell-curve targets must use ratings 1 through 5.")
            if any(Decimal(str(value)) < 0 for value in v.values()):
                raise ValueError("Bell-curve percentages cannot be negative.")
            if sum(Decimal(str(value)) for value in v.values()) != Decimal("100"):
                raise ValueError("Bell-curve target percentages must total 100.")
        return v


class Review360Request(BaseModel):
    employee_id: uuid.UUID
    review_type: Literal["SELF", "MANAGER", "PEER"]


class Review360Submission(BaseModel):
    rating: Decimal = Field(ge=0, le=5)
    comments: Optional[str] = Field(None, max_length=5000)


class PromotionRequest(BaseModel):
    employee_id: uuid.UUID
    target_band_id: uuid.UUID
    justification: str = Field(..., min_length=10, max_length=5000)


class PromotionDecision(BaseModel):
    stage: Literal["MANAGER", "HR"]
    approved: bool


# Module D: Performance Feedback, Rewards, Training
class FeedbackCreate(BaseModel):
    employee_id: uuid.UUID
    review_id: Optional[uuid.UUID] = None
    feedback_type: Literal["employee", "manager", "peer", "self"]
    rating: Decimal = Field(ge=0, le=5)
    strengths: str = Field(..., min_length=1, max_length=2000)
    improvement_areas: str = Field(..., min_length=1, max_length=2000)
    comments: Optional[str] = Field(None, max_length=3000)
    confidential: bool = False


class FeedbackResponse(BaseModel):
    id: uuid.UUID
    employee_id: uuid.UUID
    review_id: Optional[uuid.UUID]
    author_id: uuid.UUID
    feedback_type: str
    rating: Decimal
    strengths: str
    improvement_areas: str
    comments: Optional[str]
    confidential: bool
    created_at: datetime
    updated_at: datetime


class RewardCreate(BaseModel):
    employee_id: uuid.UUID
    review_id: Optional[uuid.UUID] = None
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(..., min_length=1, max_length=2000)
    reward_type: Literal["recognition", "award", "bonus", "promotion", "other"]
    monetary_value: Optional[Decimal] = Field(None, ge=0, decimal_places=2)
    effective_date: date
    approval_required: bool = True


class RewardResponse(BaseModel):
    id: uuid.UUID
    employee_id: uuid.UUID
    review_id: Optional[uuid.UUID]
    title: str
    description: str
    reward_type: str
    monetary_value: Optional[Decimal]
    effective_date: date
    approval_required: bool
    approved: bool
    approved_by: Optional[uuid.UUID]
    approved_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime


class TrainingAssignmentCreate(BaseModel):
    employee_id: uuid.UUID
    training_id: uuid.UUID
    due_date: date
    priority: Literal["low", "medium", "high", "critical"] = "medium"
    notes: Optional[str] = Field(None, max_length=1000)
    review_id: Optional[uuid.UUID] = None


class TrainingAssignmentResponse(BaseModel):
    id: uuid.UUID
    employee_id: uuid.UUID
    training_id: uuid.UUID
    assigned_by: uuid.UUID
    assigned_at: datetime
    due_date: date
    priority: str
    status: str
    progress: int
    notes: Optional[str]
    review_id: Optional[uuid.UUID]
    created_at: datetime
    updated_at: datetime


class TrainingAssignmentUpdate(BaseModel):
    status: Optional[Literal["assigned", "in_progress", "completed", "cancelled"]] = None
    progress: Optional[int] = Field(None, ge=0, le=100)
    due_date: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=1000)


# ---------------- API Endpoints ----------------

async def _ensure_and_list_cycles(db: AsyncSession) -> list[dict]:
    """Return all performance review cycles, seeding a default active annual cycle if none exist."""
    res = await db.execute(
        select(PerformanceReviewCycle).order_by(PerformanceReviewCycle.start_date.desc())
    )
    db_cycles = list(res.scalars().all())
    if not db_cycles:
        year = date.today().year
        default_cycle = PerformanceReviewCycle(
            id=uuid.uuid4(),
            name=f"{year} Annual Review",
            start_date=date(year, 1, 1),
            end_date=date(year, 12, 31),
            status="ACTIVE",
        )
        db.add(default_cycle)
        await db.commit()
        await db.refresh(default_cycle)
        db_cycles = [default_cycle]
    return [
        {
            "id": str(c.id),
            "cycle_id": str(c.id),
            "name": c.name,
            "start_date": c.start_date.isoformat() if c.start_date else "",
            "end_date": c.end_date.isoformat() if c.end_date else "",
            "status": c.status,
        }
        for c in db_cycles
    ]


@router.get(
    "/cycles",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[list[dict]],
    summary="List performance review cycles (seeds a default active cycle if none exist)",
)
async def list_cycles(
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[list[dict]]:
    """List evaluation review cycles for the authenticated tenant."""
    reject_super_admin_operational_access(claims)
    cycles = await _ensure_and_list_cycles(db)
    return APIResponse[list[dict]](
        success=True,
        message="Performance review cycles retrieved.",
        data=cycles,
        errors=None,
    )


@router.post(
    "/cycles",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Create a new evaluation review cycle",
)
async def create_cycle(
    body: CycleRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Create a performance review cycle. Requires HR Admin or above."""
    reject_super_admin_operational_access(claims)
    caller_role = normalize_operational_role(claims)
    if caller_role not in {"hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="HR Admin access required")

    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    service = PerformanceService(db)
    cycle = await service.create_review_cycle(
        name=body.name,
        start_date=body.start_date,
        end_date=body.end_date
    )
    # Audit log
    audit_entry = create_audit_entry(
        action="PERFORMANCE_CYCLE_CREATED",
        company_id=company_id,
        user_id=caller_user_id,
        actor_id=str(caller_user_id),
        entity_type="PerformanceReviewCycle",
        entity_id=str(cycle.id),
        details=f"Created performance cycle: {cycle.name}",
    )
    db.add(audit_entry)
    await db.commit()
    return APIResponse[dict](
        success=True,
        message="Performance Review Cycle created.",
        data={
            "cycle_id": str(cycle.id),
            "name": cycle.name,
            "status": cycle.status,
        },
        errors=None
    )


@router.post(
    "/goals",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Register a performance goal or OKR for tracking",
)
async def create_goal_api(
    body: GoalRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Create a goal for an employee. Requires manager access to the employee."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Validate access to target employee
    await validate_manager_access(db, body.employee_id, company_id, caller_user_id, caller_role)

    # Validate employee exists in company
    emp_stmt = select(Employee).where(
        Employee.id == body.employee_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    emp_res = await db.execute(emp_stmt)
    employee = emp_res.scalar_one_or_none()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    goal = EmployeePerformanceGoal(
        id=uuid.uuid4(),
        employee_id=body.employee_id,
        title=body.title,
        description=body.description,
        target_value=body.target_value,
        current_value="0",
        due_date=body.due_date,
        status=body.status,
    )

    db.add(goal)
    await db.commit()
    # Audit log
    audit_entry = create_audit_entry(
        action="PERFORMANCE_GOAL_CREATED",
        company_id=company_id,
        user_id=caller_user_id,
        actor_id=str(caller_user_id),
        entity_type="EmployeePerformanceGoal",
        entity_id=str(goal.id),
        details=f"Created goal '{goal.title}' for employee {body.employee_id}",
    )
    db.add(audit_entry)
    await db.commit()

    return APIResponse[dict](
        success=True,
        message="Employee goal registered successfully.",
        data={
            "id": str(goal.id),
            "employeeId": str(goal.employee_id),
            "title": goal.title,
            "status": goal.status.lower(),
        },
        errors=None
    )


@router.put(
    "/goals/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Update goal details"
)
async def update_goal_api(
    id: uuid.UUID,
    body: GoalUpdateRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Update a goal. Requires access to the goal's employee."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    stmt = select(EmployeePerformanceGoal).where(EmployeePerformanceGoal.id == id)
    res = await db.execute(stmt)
    goal = res.scalar_one_or_none()

    if not goal:
        raise HTTPException(status_code=404, detail="Goal not found.")

    # Validate access to the goal's employee
    await validate_employee_access(db, goal.employee_id, company_id, caller_user_id, caller_role)

    # Employees can only update their own goal progress
    caller_employee_id = await get_employee_id_for_user(db, caller_user_id, company_id)
    is_owner = caller_employee_id == goal.employee_id
    is_manager = caller_role in {"manager", "hr_admin", "it_admin", "executive"}

    if not is_owner and not is_manager:
        raise HTTPException(status_code=403, detail="Access denied")

    # Restrict fields based on role
    if body.title is not None:
        if not is_manager:
            raise HTTPException(status_code=403, detail="Only managers can update goal title")
        goal.title = body.title
    if body.description is not None:
        if not is_manager:
            raise HTTPException(status_code=403, detail="Only managers can update goal description")
        goal.description = body.description
    if body.target_value is not None:
        if not is_manager:
            raise HTTPException(status_code=403, detail="Only managers can update target value")
        goal.target_value = body.target_value
    if body.current_value is not None:
        # Both owner and manager can update progress
        goal.current_value = body.current_value
        try:
            val = int(body.current_value)
            if val >= 100:
                goal.status = "ACHIEVED"
            elif val > 0:
                goal.status = "IN_PROGRESS"
            else:
                goal.status = "PENDING"
        except ValueError:
            pass
    if body.due_date is not None:
        if not is_manager:
            raise HTTPException(status_code=403, detail="Only managers can update due date")
        goal.due_date = body.due_date
    if body.status is not None:
        if not is_manager:
            raise HTTPException(status_code=403, detail="Only managers can update status")
        goal.status = body.status

    await db.commit()
    return APIResponse[dict](
        success=True,
        message="Goal updated successfully.",
        data={"id": str(goal.id), "status": goal.status.lower()}
    )


@router.delete(
    "/goals/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Delete a goal"
)
async def delete_goal_api(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[None]:
    """Delete a goal. Requires HR Admin or manager of the employee."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    if caller_role not in {"hr_admin", "it_admin", "executive", "manager"}:
        raise HTTPException(status_code=403, detail="Manager or HR Admin access required")

    stmt = select(EmployeePerformanceGoal).where(EmployeePerformanceGoal.id == id)
    res = await db.execute(stmt)
    goal = res.scalar_one_or_none()

    if not goal:
        raise HTTPException(status_code=404, detail="Goal not found.")

    # Validate access to the goal's employee
    await validate_manager_access(db, goal.employee_id, company_id, caller_user_id, caller_role)

    await db.delete(goal)
    await db.commit()

    return APIResponse[None](success=True, message="Goal deleted.", data=None)


@router.post(
    "/goals/assign",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Assign a goal to an employee"
)
async def assign_goal_api(
    body: GoalRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Assign a goal to an employee. Requires manager access."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Validate manager access to target employee
    await validate_manager_access(db, body.employee_id, company_id, caller_user_id, caller_role)

    # Validate employee exists in company
    emp_stmt = select(Employee).where(
        Employee.id == body.employee_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    emp_res = await db.execute(emp_stmt)
    employee = emp_res.scalar_one_or_none()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    goal = EmployeePerformanceGoal(
        id=uuid.uuid4(),
        employee_id=body.employee_id,
        title=body.title,
        description=body.description,
        target_value=body.target_value,
        current_value="0",
        due_date=body.due_date,
        status=body.status,
    )

    db.add(goal)
    await db.commit()

    return APIResponse[dict](
        success=True,
        message="Goal assigned.",
        data={"id": str(goal.id)}
    )


@router.post(
    "/goals/{id}/complete",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Complete a goal"
)
async def complete_goal_api(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Mark a goal as completed. Employee can complete their own goal; managers can complete any."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    stmt = select(EmployeePerformanceGoal).where(EmployeePerformanceGoal.id == id)
    res = await db.execute(stmt)
    goal = res.scalar_one_or_none()

    if not goal:
        raise HTTPException(status_code=404, detail="Goal not found.")

    # Validate access
    caller_employee_id = await get_employee_id_for_user(db, caller_user_id, company_id)
    is_owner = caller_employee_id == goal.employee_id
    is_manager = caller_role in {"manager", "hr_admin", "it_admin", "executive"}

    if not is_owner and not is_manager:
        raise HTTPException(status_code=403, detail="Access denied")

    goal.current_value = "100"
    goal.status = "ACHIEVED"
    await db.commit()

    return APIResponse[dict](
        success=True,
        message="Goal marked as completed.",
        data={"id": str(goal.id)}
    )


@router.post(
    "/reviews",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Initialize performance review parameters",
)
async def init_review(
    body: ReviewInitRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Initialize a performance review. Requires manager access to the employee."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Validate manager access to target employee
    await validate_manager_access(db, body.employee_id, company_id, caller_user_id, caller_role)

    # Validate cycle exists and belongs to company
    cycle_stmt = select(PerformanceReviewCycle).where(
        PerformanceReviewCycle.id == body.cycle_id,
    )
    cycle_res = await db.execute(cycle_stmt)
    cycle = cycle_res.scalar_one_or_none()

    if not cycle:
        raise HTTPException(status_code=404, detail="Review cycle not found")

    # Validate employee exists in company
    emp_stmt = select(Employee).where(
        Employee.id == body.employee_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    emp_res = await db.execute(emp_stmt)
    employee = emp_res.scalar_one_or_none()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    # Check for duplicate review
    existing_stmt = select(PerformanceReview).where(
        PerformanceReview.cycle_id == body.cycle_id,
        PerformanceReview.employee_id == body.employee_id,
    )
    existing_res = await db.execute(existing_stmt)
    if existing_res.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Review already exists for this employee in this cycle")

    reviewer_id = caller_user_id if caller_role in {"manager", "hr_admin", "it_admin", "executive"} else None

    review = PerformanceReview(
        id=uuid.uuid4(),
        cycle_id=body.cycle_id,
        employee_id=body.employee_id,
        reviewer_id=reviewer_id,
        self_rating=body.self_rating,
        reviewer_rating=body.reviewer_rating,
        status="DRAFT",
    )

    db.add(review)
    await db.commit()

    return APIResponse[dict](
        success=True,
        message="Performance review sheet initialized.",
        data={
            "id": str(review.id),
            "employeeId": str(review.employee_id),
            "status": review.status.lower(),
        },
        errors=None
    )


@router.put(
    "/reviews/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Update performance review details"
)
async def update_review_api(
    id: uuid.UUID,
    body: ReviewUpdateRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Update a performance review. Requires manager access."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    stmt = select(PerformanceReview).where(PerformanceReview.id == id)
    res = await db.execute(stmt)
    review = res.scalar_one_or_none()

    if not review:
        raise HTTPException(status_code=404, detail="Performance review not found.")

    # Validate access to the review's employee
    await validate_manager_access(db, review.employee_id, company_id, caller_user_id, caller_role)

    # Prevent modification of completed reviews
    if review.status == "COMPLETED":
        raise HTTPException(status_code=409, detail="Cannot modify completed review")

    # Employees can only update self_rating on their own review
    caller_employee_id = await get_employee_id_for_user(db, caller_user_id, company_id)
    is_owner = caller_employee_id == review.employee_id
    is_manager = caller_role in {"manager", "hr_admin", "it_admin", "executive"}

    if body.reviewer_rating is not None:
        if not is_manager:
            raise HTTPException(status_code=403, detail="Only managers can update reviewer rating")
        review.reviewer_rating = body.reviewer_rating
    if body.review_status is not None:
        if not is_manager:
            raise HTTPException(status_code=403, detail="Only managers can update review status")
        review.status = body.review_status
    if body.manager_comments is not None:
        if not is_manager:
            raise HTTPException(status_code=403, detail="Only managers can update manager comments")
        review.ai_review_justification = body.manager_comments

    await db.commit()
    return APIResponse[dict](
        success=True,
        message="Review updated successfully.",
        data={"id": str(review.id), "status": review.status.lower()}
    )


@router.delete(
    "/reviews/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Delete a performance review"
)
async def delete_review_api(
    id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[None]:
    """Delete a performance review. Requires HR Admin."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_role = normalize_operational_role(claims)

    if caller_role not in {"hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="HR Admin access required")

    stmt = select(PerformanceReview).where(PerformanceReview.id == id)
    res = await db.execute(stmt)
    review = res.scalar_one_or_none()

    if not review:
        raise HTTPException(status_code=404, detail="Performance review not found.")

    # Validate employee belongs to company
    emp_stmt = select(Employee).where(
        Employee.id == review.employee_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    emp_res = await db.execute(emp_stmt)
    if not emp_res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Performance review not found.")

    await db.delete(review)
    await db.commit()
    return APIResponse[None](success=True, message="Review deleted.", data=None)


@router.post(
    "/reviews/bulk-delete",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Bulk delete performance reviews"
)
async def bulk_delete_reviews_api(
    body: BulkDeleteRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[None]:
    """Bulk delete performance reviews. Requires HR Admin."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_role = normalize_operational_role(claims)

    if caller_role not in {"hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="HR Admin access required")

    uuids = [safe_uuid(uid_str) for uid_str in body.ids]

    # Validate all reviews belong to company
    stmt = select(PerformanceReview.id).where(
        PerformanceReview.id.in_(uuids),
    )
    res = await db.execute(stmt)
    review_ids = {row[0] for row in res.all()}

    if len(review_ids) != len(uuids):
        raise HTTPException(status_code=404, detail="One or more reviews not found")

    # Check employee company membership
    emp_stmt = select(Employee.id).where(
        Employee.id.in_(
            select(PerformanceReview.employee_id).where(PerformanceReview.id.in_(uuids))
        ),
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    emp_res = await db.execute(emp_stmt)
    if len(emp_res.all()) != len(uuids):
        raise HTTPException(status_code=403, detail="Access denied: cross-tenant operation")

    stmt = delete(PerformanceReview).where(PerformanceReview.id.in_(uuids))
    await db.execute(stmt)
    await db.commit()
    return APIResponse[None](success=True, message="Bulk reviews deleted.", data=None)


@router.post(
    "/reviews/bulk-status",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Bulk set reviews status"
)
async def bulk_status_reviews_api(
    body: BulkStatusRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[None]:
    """Bulk update review status. Requires HR Admin or Manager."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    if caller_role not in {"hr_admin", "it_admin", "executive", "manager"}:
        raise HTTPException(status_code=403, detail="Manager or HR Admin access required")

    uuids = [safe_uuid(uid_str) for uid_str in body.ids]
    status_val = body.status.upper()

    # Validate all reviews belong to company and caller has access
    stmt = select(PerformanceReview).where(PerformanceReview.id.in_(uuids))
    res = await db.execute(stmt)
    reviews = res.scalars().all()

    if len(reviews) != len(uuids):
        raise HTTPException(status_code=404, detail="One or more reviews not found")

    for review in reviews:
        await validate_manager_access(db, review.employee_id, company_id, caller_user_id, caller_role)
        if review.status == "COMPLETED" and status_val != "COMPLETED":
            raise HTTPException(status_code=409, detail=f"Cannot change status of completed review {review.id}")

    stmt = update(PerformanceReview).where(PerformanceReview.id.in_(uuids)).values(status=status_val)
    await db.execute(stmt)
    await db.commit()
    return APIResponse[None](success=True, message="Bulk status updated.", data=None)


@router.post(
    "/reviews/import",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[None],
    summary="Import multiple performance reviews"
)
async def import_reviews_api(
    body: dict,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[None]:
    """Import multiple performance reviews. Requires HR Admin."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_role = normalize_operational_role(claims)

    if caller_role not in {"hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="HR Admin access required")

    reviews_data = body.get("reviews", []) if isinstance(body, dict) else []
    if isinstance(body, list):
        reviews_data = body

    created_count = 0
    for rev in reviews_data:
        if isinstance(rev, dict) and "employee_id" in rev and "cycle_id" in rev:
            # Validate employee belongs to company
            emp_stmt = select(Employee).where(
                Employee.id == uuid.UUID(str(rev["employee_id"])),
                Employee.company_id == company_id,
                Employee.is_deleted == False,
            )
            emp_res = await db.execute(emp_stmt)
            if not emp_res.scalar_one_or_none():
                continue

            # Validate cycle exists
            cycle_stmt = select(PerformanceReviewCycle).where(
                PerformanceReviewCycle.id == uuid.UUID(str(rev["cycle_id"])),
            )
            cycle_res = await db.execute(cycle_stmt)
            if not cycle_res.scalar_one_or_none():
                continue

            # Check for duplicate
            existing_stmt = select(PerformanceReview).where(
                PerformanceReview.cycle_id == uuid.UUID(str(rev["cycle_id"])),
                PerformanceReview.employee_id == uuid.UUID(str(rev["employee_id"])),
            )
            existing_res = await db.execute(existing_stmt)
            if existing_res.scalar_one_or_none():
                continue

            new_review = PerformanceReview(
                id=uuid.uuid4(),
                employee_id=uuid.UUID(str(rev["employee_id"])),
                cycle_id=uuid.UUID(str(rev["cycle_id"])),
                reviewer_id=uuid.UUID(str(rev["reviewer_id"])) if rev.get("reviewer_id") else None,
                status=rev.get("status", "DRAFT").upper(),
                self_rating=Decimal(str(rev["self_rating"])) if rev.get("self_rating") is not None else None,
                reviewer_rating=Decimal(str(rev["reviewer_rating"])) if rev.get("reviewer_rating") is not None else None,
                ai_review_justification=rev.get("summary_notes"),
            )
            db.add(new_review)
            created_count += 1

    if created_count > 0:
        await db.commit()

    return APIResponse[None](
        success=True,
        message=f"{created_count} performance reviews imported successfully.",
        data=None,
    )


@router.post(
    "/reviews/{review_id}/evaluate",
    response_model=APIResponse[dict],
    summary="Trigger local LLM performance review and predictions calculation",
)
async def evaluate_review(
    review_id: uuid.UUID,
    body: EvaluateRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Evaluate review with AI. Requires HR Admin or Manager access to employee."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    stmt = select(PerformanceReview).where(PerformanceReview.id == review_id)
    res = await db.execute(stmt)
    review = res.scalar_one_or_none()

    if not review:
        raise HTTPException(status_code=404, detail="Performance review not found.")

    # Validate access
    await validate_manager_access(db, review.employee_id, company_id, caller_user_id, caller_role)

    service = PerformanceService(db)
    try:
        review = await service.evaluate_employee_performance(review_id, model=body.model)
    except ValueError as val_err:
        raise HTTPException(status_code=404, detail=str(val_err))

    return APIResponse[dict](
        success=True,
        message="Performance AI evaluation scorecard completed successfully.",
        data={
            "review_id": str(review.id),
            "ai_overall_score": float(review.ai_overall_score) if review.ai_overall_score else None,
            "ai_review_justification": review.ai_review_justification,
            "promotion_recommendation": review.promotion_recommendation,
            "salary_increment_percentage": float(review.salary_increment_percentage) if review.salary_increment_percentage else None,
            "skill_gap_analysis": review.skill_gap_analysis,
            "learning_recommendations": review.learning_recommendations,
            "status": review.status,
        },
        errors=None
    )


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    summary="Get all performance data for the authenticated user's scope"
)
async def get_performance_data(
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[dict]:
    """Get performance data scoped to the caller's permissions."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Determine visible employee IDs based on role
    if caller_role in {"hr_admin", "it_admin", "executive"}:
        # Full company access
        employee_ids = None
    else:
        # Get caller's employee ID
        caller_employee_id = await get_employee_id_for_user(db, caller_user_id, company_id)
        if not caller_employee_id:
            raise HTTPException(status_code=403, detail="Employee record not found")

        if caller_role == "manager":
            # Manager sees direct reports and department employees
            mgr_stmt = select(Manager.id).where(
                Manager.user_id == caller_user_id,
                Manager.company_id == company_id,
                Manager.is_deleted == False,
            )
            mgr_res = await db.execute(mgr_stmt)
            manager_ids = {row[0] for row in mgr_res.all()}

            dept_stmt = select(Department.id).where(
                Department.company_id == company_id,
                Department.manager_id == caller_user_id,
                Department.is_deleted == False,
            )
            dept_res = await db.execute(dept_stmt)
            dept_ids = {row[0] for row in dept_res.all()}

            team_filters = []
            if manager_ids:
                team_filters.append(Employee.reporting_manager_id.in_(manager_ids))
                team_filters.append(Employee.manager_id.in_(manager_ids))
            if dept_ids:
                team_filters.append(Employee.department_id.in_(dept_ids))

            if team_filters:
                team_stmt = select(Employee.id).where(
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                    or_(*team_filters),
                )
                team_res = await db.execute(team_stmt)
                team_emp_ids = {row[0] for row in team_res.all()}
                employee_ids = team_emp_ids | {caller_employee_id}
            else:
                employee_ids = {caller_employee_id}
        else:
            # Employee only sees their own data
            employee_ids = {caller_employee_id}

    # Query reviews
    reviews_stmt = select(PerformanceReview).options(selectinload(PerformanceReview.employee))
    if employee_ids is not None:
        reviews_stmt = reviews_stmt.where(PerformanceReview.employee_id.in_(employee_ids))
    reviews_res = await db.execute(reviews_stmt)
    db_reviews = reviews_res.scalars().all()

    # Query goals
    goals_stmt = select(EmployeePerformanceGoal).options(selectinload(EmployeePerformanceGoal.employee))
    if employee_ids is not None:
        goals_stmt = goals_stmt.where(EmployeePerformanceGoal.employee_id.in_(employee_ids))
    goals_res = await db.execute(goals_stmt)
    db_goals = goals_res.scalars().all()

    # Map reviews to frontend format
    reviews_list = []
    for r in db_reviews:
        if not r.employee:
            continue
        reviews_list.append({
            "id": str(r.id),
            "employeeId": str(r.employee_id),
            "employeeName": f"{r.employee.first_name} {r.employee.last_name}",
            "employeeIdCode": r.employee.employee_id,
            "department": r.employee.department,
            "designation": r.employee.designation,
            "managerName": None,
            "overallRating": float(r.reviewer_rating or r.self_rating) if (r.reviewer_rating or r.self_rating) else None,
            "kpiScore": float(r.ai_overall_score * 20) if r.ai_overall_score else None,
            "productivity": None,
            "attendance": None,
            "communication": None,
            "leadership": None,
            "teamwork": None,
            "innovation": None,
            "problemSolving": None,
            "technicalSkills": None,
            "discipline": None,
            "goalProgress": None,
            "achievements": "",
            "challenges": "",
            "feedback": "",
            "managerComments": r.ai_review_justification or "",
            "promotionEligible": r.promotion_recommendation,
            "promotionStatus": "eligible" if r.promotion_recommendation else "not_recommended",
            "salaryIncrement": float(r.salary_increment_percentage) if r.salary_increment_percentage else None,
            "bonusRecommendation": None,
            "reviewStatus": r.status.lower(),
            "reviewDate": r.created_at.strftime("%Y-%m-%d") if r.created_at else "",
            "lastReview": "",
            "nextReview": "",
            "createdAt": r.created_at.isoformat() if r.created_at else ""
        })

    # Map goals to frontend format
    goals_list = []
    for g in db_goals:
        progress_val = 0
        try:
            progress_val = int(g.current_value)
        except ValueError:
            pass

        goals_list.append({
            "id": str(g.id),
            "employeeId": str(g.employee_id),
            "title": g.title,
            "description": g.description or "",
            "progress": progress_val,
            "status": g.status.lower(),
            "priority": "medium",
            "dueDate": g.due_date.strftime("%Y-%m-%d") if g.due_date else "",
            "createdAt": g.created_at.isoformat() if g.created_at else ""
        })

    cycles_list = await _ensure_and_list_cycles(db)

    return APIResponse[dict](
        success=True,
        message="Performance data retrieved.",
        data={
            "reviews": reviews_list,
            "goals": goals_list,
            "cycles": cycles_list,
            "feedback360": [],
            "rewards": [],
            "courses": []
        },
        errors=None
    )


# ---------------------------------------------------------------------------
# Batch 6: tenant-safe 360 reviews, calibration, and promotion pipeline
# ---------------------------------------------------------------------------
from app.api.v2.enterprise_dependencies import (
    company_id as _tenant_id, ok as _ok, require_admin as _require_admin,
    require_manager as _require_manager, translate as _translate, user_id as _actor_id,
)


@router.post("/enterprise/cycles", status_code=201)
async def create_enterprise_cycle(
    body: EnterpriseCycleRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)]
):
    """Create enterprise performance cycle. Requires HR Admin."""
    reject_super_admin_operational_access(claims)
    caller_role = normalize_operational_role(claims)
    if caller_role not in {"hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="HR Admin access required")

    try:
        cycle = await PerformanceEnterpriseService(db).create_cycle(
            company_id=_tenant_id(claims), **body.model_dump()
        )
        return _ok({"id": str(cycle.id), "status": cycle.status, "bell_curve_targets": cycle.bell_curve_targets})
    except ValueError as exc:
        _translate(exc)


@router.post("/enterprise/cycles/{cycle_id}/reviews", status_code=201)
async def add_360_review(
    cycle_id: uuid.UUID,
    body: Review360Request,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)]
):
    """Add a 360 review. Reviewer must be in the same company."""
    reject_super_admin_operational_access(claims)
    caller_user_id = _actor_id(claims)
    caller_role = normalize_operational_role(claims)
    company_id = _tenant_id(claims)

    try:
        # Validate reviewer access to employee
        if body.review_type != "SELF":
            await validate_manager_access(db, body.employee_id, company_id, caller_user_id, caller_role)
        else:
            # Self review - verify it's the employee's own user
            emp_stmt = select(Employee).where(
                Employee.id == body.employee_id,
                Employee.company_id == company_id,
                Employee.user_id == caller_user_id,
                Employee.is_deleted == False,
            )
            emp_res = await db.execute(emp_stmt)
            if not emp_res.scalar_one_or_none():
                raise HTTPException(status_code=403, detail="Self review must be for your own employee record")

        review = await PerformanceEnterpriseService(db).add_review(
            company_id=company_id, cycle_id=cycle_id, employee_id=body.employee_id,
            reviewer_id=caller_user_id, review_type=body.review_type,
        )
        return _ok({"id": str(review.id), "review_type": review.review_type, "status": review.status})
    except (ValueError, LookupError, PermissionError) as exc:
        _translate(exc)


@router.post("/enterprise/reviews/{review_id}/submit")
async def submit_360_review(
    review_id: uuid.UUID,
    body: Review360Submission,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)]
):
    """Submit a 360 review. Only the assigned reviewer can submit."""
    reject_super_admin_operational_access(claims)
    try:
        review = await PerformanceEnterpriseService(db).submit_review(
            review_id, company_id=_tenant_id(claims), reviewer_id=_actor_id(claims),
            rating=float(body.rating), comments=body.comments,
        )
        return _ok({"id": str(review.id), "status": review.status, "rating": float(review.rating)})
    except (ValueError, LookupError, PermissionError) as exc:
        _translate(exc)


@router.post("/enterprise/cycles/{cycle_id}/calibrate")
async def calibrate_enterprise_cycle(
    cycle_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)]
):
    """Calibrate cycle. Requires HR Admin."""
    reject_super_admin_operational_access(claims)
    caller_role = normalize_operational_role(claims)
    if caller_role not in {"hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="HR Admin access required")

    try:
        run = await PerformanceEnterpriseService(db).calibrate_cycle(
            cycle_id, company_id=_tenant_id(claims), actor_id=_actor_id(claims)
        )
        return _ok({"id": str(run.id), "status": run.status, **run.result_json})
    except (ValueError, LookupError) as exc:
        _translate(exc)


@router.post("/enterprise/cycles/{cycle_id}/promotions", status_code=201)
async def create_promotion(
    cycle_id: uuid.UUID,
    body: PromotionRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)]
):
    """Create promotion request. Requires Manager."""
    reject_super_admin_operational_access(claims)
    caller_role = normalize_operational_role(claims)
    if caller_role not in {"manager", "hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="Manager access required")

    # Validate manager access to employee
    await validate_manager_access(db, body.employee_id, _tenant_id(claims), _actor_id(claims), caller_role)

    try:
        promotion = await PerformanceEnterpriseService(db).create_promotion_request(
            company_id=_tenant_id(claims), cycle_id=cycle_id, requested_by=_actor_id(claims), **body.model_dump(),
        )
        return _ok({"id": str(promotion.id), "status": promotion.status, "recommended_increment_percentage": float(promotion.recommended_increment_percentage)})
    except (ValueError, LookupError) as exc:
        _translate(exc)


@router.post("/enterprise/promotions/{promotion_id}/decision")
async def decide_promotion(
    promotion_id: uuid.UUID,
    body: PromotionDecision,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)]
):
    """Decide on promotion. Requires Manager (for MANAGER stage) or HR Admin (for HR stage)."""
    reject_super_admin_operational_access(claims)
    caller_role = normalize_operational_role(claims)
    
    if body.stage == "MANAGER" and caller_role not in {"manager", "hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="Manager access required")
    if body.stage == "HR" and caller_role not in {"hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="HR Admin access required")

    try:
        promotion = await PerformanceEnterpriseService(db).decide_promotion(
            promotion_id, company_id=_tenant_id(claims), actor_id=_actor_id(claims), **body.model_dump(),
        )
        return _ok({"id": str(promotion.id), "status": promotion.status})
    except (ValueError, LookupError) as exc:
        _translate(exc)


# ── Module D: Performance Feedback, Rewards, Training Assignments ─────────────

@router.post(
    "/feedback",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[FeedbackResponse],
    summary="Submit performance feedback",
)
async def create_feedback(
    body: FeedbackCreate,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[FeedbackResponse]:
    """Submit performance feedback (employee, manager, peer, or self)."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    author_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Validate employee exists and belongs to company
    emp_stmt = select(Employee).where(
        Employee.id == body.employee_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    emp_res = await db.execute(emp_stmt)
    employee = emp_res.scalar_one_or_none()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    # Validate review exists if provided and belongs to employee
    if body.review_id:
        review_stmt = select(PerformanceReview).where(
            PerformanceReview.id == body.review_id,
            PerformanceReview.employee_id == body.employee_id,
        )
        review_res = await db.execute(review_stmt)
        review = review_res.scalar_one_or_none()
        if not review:
            raise HTTPException(status_code=404, detail="Review not found for this employee")

    # Validate feedback type matches caller's role
    if body.feedback_type == "self":
        caller_employee_id = await get_employee_id_for_user(db, author_id, company_id)
        if caller_employee_id != body.employee_id:
            raise HTTPException(status_code=403, detail="Self feedback can only be submitted for yourself")
    elif body.feedback_type == "manager":
        if caller_role not in {"manager", "hr_admin", "it_admin", "executive"}:
            raise HTTPException(status_code=403, detail="Only managers can submit manager feedback")
        # Verify manager relationship
        await validate_manager_access(db, body.employee_id, company_id, author_id, caller_role)
    elif body.feedback_type == "peer":
        # Peer feedback - must be in same company, different employee
        caller_employee_id = await get_employee_id_for_user(db, author_id, company_id)
        if caller_employee_id == body.employee_id:
            raise HTTPException(status_code=403, detail="Cannot submit peer feedback for yourself")
        # Could add additional validation for peer relationship (same department, project, etc.)
    elif body.feedback_type == "employee":
        # Employee feedback (upward feedback) - employee providing feedback about manager
        caller_employee_id = await get_employee_id_for_user(db, author_id, company_id)
        if caller_employee_id == body.employee_id:
            raise HTTPException(status_code=403, detail="Cannot submit employee feedback for yourself")
        # Verify the target is actually a manager of the caller
        target_emp_stmt = select(Employee).where(
            Employee.id == body.employee_id,
            Employee.company_id == company_id,
        )
        target_emp_res = await db.execute(target_emp_stmt)
        target_employee = target_emp_res.scalar_one_or_none()
        if not target_employee:
            raise HTTPException(status_code=404, detail="Target employee not found")
        # Check if target is caller's manager
        if target_employee.id != caller_employee_id and \
           target_employee.id != employee.reporting_manager_id and \
           target_employee.id != employee.manager_id:
            raise HTTPException(status_code=403, detail="Can only provide employee feedback for your manager")

    # Check for duplicate feedback (same author, employee, review, type)
    if body.review_id:
        dup_stmt = select(PerformanceFeedback).where(
            PerformanceFeedback.author_id == author_id,
            PerformanceFeedback.employee_id == body.employee_id,
            PerformanceFeedback.review_id == body.review_id,
            PerformanceFeedback.feedback_type == body.feedback_type,
            PerformanceFeedback.company_id == company_id,
        )
        dup_res = await db.execute(dup_stmt)
        if dup_res.scalar_one_or_none():
            raise HTTPException(status_code=409, detail="Feedback already submitted for this review")

    feedback = PerformanceFeedback(
        id=uuid.uuid4(),
        company_id=company_id,
        employee_id=body.employee_id,
        review_id=body.review_id,
        author_id=author_id,
        feedback_type=body.feedback_type,
        rating=body.rating,
        strengths=body.strengths,
        improvement_areas=body.improvement_areas,
        comments=body.comments,
        confidential=body.confidential,
    )
    db.add(feedback)
    await db.commit()
    await db.refresh(feedback)

    # Audit log
    audit_entry = create_audit_entry(
        action="PERFORMANCE_FEEDBACK_CREATED",
        company_id=company_id,
        user_id=author_id,
        actor_id=str(author_id),
        entity_type="PerformanceFeedback",
        entity_id=str(feedback.id),
        details=f"Submitted {body.feedback_type} feedback for employee {body.employee_id} (rating: {body.rating})",
    )
    db.add(audit_entry)
    await db.commit()

    return APIResponse[FeedbackResponse](
        success=True,
        message="Performance feedback submitted successfully.",
        data=FeedbackResponse(
            id=feedback.id,
            employee_id=feedback.employee_id,
            review_id=feedback.review_id,
            author_id=feedback.author_id,
            feedback_type=feedback.feedback_type,
            rating=feedback.rating,
            strengths=feedback.strengths,
            improvement_areas=feedback.improvement_areas,
            comments=feedback.comments,
            confidential=feedback.confidential,
            created_at=feedback.created_at,
            updated_at=feedback.updated_at,
        ),
        errors=None,
    )


@router.post(
    "/rewards",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[RewardResponse],
    summary="Create performance reward",
)
async def create_reward(
    body: RewardCreate,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[RewardResponse]:
    """Create a performance reward or recognition. Requires Manager or HR Admin."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Validate caller has permission to create rewards
    if caller_role not in {"manager", "hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="Manager or HR Admin access required")

    # Validate manager access to target employee
    await validate_manager_access(db, body.employee_id, company_id, caller_user_id, caller_role)

    # Validate employee exists and belongs to company
    emp_stmt = select(Employee).where(
        Employee.id == body.employee_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    emp_res = await db.execute(emp_stmt)
    employee = emp_res.scalar_one_or_none()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    # Validate review exists if provided
    if body.review_id:
        review_stmt = select(PerformanceReview).where(
            PerformanceReview.id == body.review_id,
            PerformanceReview.employee_id == body.employee_id,
        )
        review_res = await db.execute(review_stmt)
        review = review_res.scalar_one_or_none()
        if not review:
            raise HTTPException(status_code=404, detail="Review not found for this employee")

    # Validate monetary value
    if body.monetary_value is not None:
        if body.monetary_value < 0:
            raise HTTPException(status_code=422, detail="Monetary value cannot be negative")
        if body.monetary_value > Decimal("999999999.99"):
            raise HTTPException(status_code=422, detail="Monetary value exceeds maximum allowed")

    # Check for duplicate reward (same employee, review, title, type)
    if body.review_id:
        dup_stmt = select(PerformanceReward).where(
            PerformanceReward.employee_id == body.employee_id,
            PerformanceReward.review_id == body.review_id,
            PerformanceReward.title == body.title,
            PerformanceReward.reward_type == body.reward_type,
            PerformanceReward.company_id == company_id,
        )
        dup_res = await db.execute(dup_stmt)
        if dup_res.scalar_one_or_none():
            raise HTTPException(status_code=409, detail="Reward already exists for this review")

    reward = PerformanceReward(
        id=uuid.uuid4(),
        company_id=company_id,
        employee_id=body.employee_id,
        review_id=body.review_id,
        title=body.title,
        description=body.description,
        reward_type=body.reward_type,
        monetary_value=body.monetary_value,
        effective_date=body.effective_date,
        approval_required=body.approval_required,
        approved=False,
    )
    db.add(reward)
    await db.commit()
    await db.refresh(reward)

    # Audit log
    audit_entry = create_audit_entry(
        action="PERFORMANCE_REWARD_CREATED",
        company_id=company_id,
        user_id=caller_user_id,
        actor_id=str(caller_user_id),
        entity_type="PerformanceReward",
        entity_id=str(reward.id),
        details=f"Created {body.reward_type} reward '{body.title}' for employee {body.employee_id} (value: {body.monetary_value})",
    )
    db.add(audit_entry)
    await db.commit()

    return APIResponse[RewardResponse](
        success=True,
        message="Performance reward created successfully.",
        data=RewardResponse(
            id=reward.id,
            employee_id=reward.employee_id,
            review_id=reward.review_id,
            title=reward.title,
            description=reward.description,
            reward_type=reward.reward_type,
            monetary_value=reward.monetary_value,
            effective_date=reward.effective_date,
            approval_required=reward.approval_required,
            approved=reward.approved,
            approved_by=reward.approved_by,
            approved_at=reward.approved_at,
            created_at=reward.created_at,
            updated_at=reward.updated_at,
        ),
        errors=None,
    )


@router.post(
    "/rewards/{reward_id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[RewardResponse],
    summary="Approve a performance reward",
)
async def approve_reward(
    reward_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[RewardResponse]:
    """Approve a performance reward. Requires HR Admin or Finance Admin. Prevents self-approval."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Validate caller has approval permission
    if caller_role not in {"hr_admin", "it_admin", "executive"}:
        # Check for finance_admin role if it exists
        if caller_role != "finance_admin":
            raise HTTPException(status_code=403, detail="HR Admin or Finance Admin access required")

    stmt = select(PerformanceReward).where(
        PerformanceReward.id == reward_id,
        PerformanceReward.company_id == company_id,
    )
    res = await db.execute(stmt)
    reward = res.scalar_one_or_none()

    if not reward:
        raise HTTPException(status_code=404, detail="Reward not found")

    # Prevent self-approval
    if reward.employee_id:
        emp_stmt = select(Employee).where(
            Employee.id == reward.employee_id,
            Employee.user_id == caller_user_id,
        )
        emp_res = await db.execute(emp_stmt)
        if emp_res.scalar_one_or_none():
            raise HTTPException(status_code=403, detail="Cannot approve your own reward")

    if reward.approved:
        raise HTTPException(status_code=409, detail="Reward already approved")

    # Validate reward requires approval
    if not reward.approval_required:
        raise HTTPException(status_code=409, detail="Reward does not require approval")

    reward.approved = True
    reward.approved_by = caller_user_id
    reward.approved_at = datetime.now(timezone.utc)
    reward.updated_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(reward)

    # TODO: Add audit log entry

    return APIResponse[RewardResponse](
        success=True,
        message="Performance reward approved successfully.",
        data=RewardResponse(
            id=reward.id,
            employee_id=reward.employee_id,
            review_id=reward.review_id,
            title=reward.title,
            description=reward.description,
            reward_type=reward.reward_type,
            monetary_value=reward.monetary_value,
            effective_date=reward.effective_date,
            approval_required=reward.approval_required,
            approved=reward.approved,
            approved_by=reward.approved_by,
            approved_at=reward.approved_at,
            created_at=reward.created_at,
            updated_at=reward.updated_at,
        ),
        errors=None,
    )


@router.post(
    "/rewards/{reward_id}/reject",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[RewardResponse],
    summary="Reject a performance reward",
)
async def reject_reward(
    reward_id: uuid.UUID,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[RewardResponse]:
    """Reject a performance reward. Requires HR Admin or Finance Admin."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    if caller_role not in {"hr_admin", "it_admin", "executive", "finance_admin"}:
        raise HTTPException(status_code=403, detail="HR Admin or Finance Admin access required")

    stmt = select(PerformanceReward).where(
        PerformanceReward.id == reward_id,
        PerformanceReward.company_id == company_id,
    )
    res = await db.execute(stmt)
    reward = res.scalar_one_or_none()

    if not reward:
        raise HTTPException(status_code=404, detail="Reward not found")

    if reward.approved:
        raise HTTPException(status_code=409, detail="Cannot reject an approved reward")

    # Soft delete or mark as rejected - for now we'll delete
    await db.delete(reward)
    await db.commit()

    # TODO: Add audit log entry

    return APIResponse[RewardResponse](
        success=True,
        message="Performance reward rejected.",
        data=None,
    )


@router.post(
    "/training/assign",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[TrainingAssignmentResponse],
    summary="Assign training to employee",
)
async def assign_training(
    body: TrainingAssignmentCreate,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[TrainingAssignmentResponse]:
    """Assign a training course to an employee. Requires Manager or HR Admin."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Validate caller has permission to assign training
    if caller_role not in {"manager", "hr_admin", "it_admin", "executive"}:
        raise HTTPException(status_code=403, detail="Manager or HR Admin access required")

    # Validate manager access to target employee
    await validate_manager_access(db, body.employee_id, company_id, caller_user_id, caller_role)

    # Validate employee exists and belongs to company
    emp_stmt = select(Employee).where(
        Employee.id == body.employee_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    emp_res = await db.execute(emp_stmt)
    employee = emp_res.scalar_one_or_none()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    # Validate training exists and belongs to company
    training_stmt = select(TrainingCourse).where(
        TrainingCourse.id == body.training_id,
        TrainingCourse.company_id == company_id,
        TrainingCourse.is_active == True,
    )
    training_res = await db.execute(training_stmt)
    training = training_res.scalar_one_or_none()
    if not training:
        raise HTTPException(status_code=404, detail="Training course not found")

    # Validate review exists if provided
    if body.review_id:
        review_stmt = select(PerformanceReview).where(
            PerformanceReview.id == body.review_id,
            PerformanceReview.employee_id == body.employee_id,
        )
        review_res = await db.execute(review_stmt)
        review = review_res.scalar_one_or_none()
        if not review:
            raise HTTPException(status_code=404, detail="Review not found for this employee")

    # Check for duplicate assignment
    dup_stmt = select(TrainingAssignment).where(
        TrainingAssignment.employee_id == body.employee_id,
        TrainingAssignment.training_id == body.training_id,
        TrainingAssignment.company_id == company_id,
        TrainingAssignment.status.in_(["assigned", "in_progress"]),
    )
    dup_res = await db.execute(dup_stmt)
    if dup_res.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Training already assigned to this employee")

    assignment = TrainingAssignment(
        id=uuid.uuid4(),
        company_id=company_id,
        employee_id=body.employee_id,
        training_id=body.training_id,
        assigned_by=caller_user_id,  # Set from authenticated user, not request body
        assigned_at=datetime.now(timezone.utc),
        due_date=body.due_date,
        priority=body.priority,
        status="assigned",
        progress=0,
        notes=body.notes,
        review_id=body.review_id,
    )
    db.add(assignment)
    await db.commit()
    await db.refresh(assignment)

    # TODO: Add audit log entry

    return APIResponse[TrainingAssignmentResponse](
        success=True,
        message="Training assigned successfully.",
        data=TrainingAssignmentResponse(
            id=assignment.id,
            employee_id=assignment.employee_id,
            training_id=assignment.training_id,
            assigned_by=assignment.assigned_by,
            assigned_at=assignment.assigned_at,
            due_date=assignment.due_date,
            priority=assignment.priority,
            status=assignment.status,
            progress=assignment.progress,
            notes=assignment.notes,
            review_id=assignment.review_id,
            created_at=assignment.created_at,
            updated_at=assignment.updated_at,
        ),
        errors=None,
    )


@router.patch(
    "/training/{assignment_id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[TrainingAssignmentResponse],
    summary="Update training assignment",
)
async def update_training_assignment(
    assignment_id: uuid.UUID,
    body: TrainingAssignmentUpdate,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[TrainingAssignmentResponse]:
    """Update training assignment status and progress. Employee can update their own progress; managers can update status."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    stmt = select(TrainingAssignment).where(
        TrainingAssignment.id == assignment_id,
        TrainingAssignment.company_id == company_id,
    )
    res = await db.execute(stmt)
    assignment = res.scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=404, detail="Training assignment not found")

    # Validate employee belongs to company
    emp_stmt = select(Employee).where(
        Employee.id == assignment.employee_id,
        Employee.company_id == company_id,
        Employee.is_deleted == False,
    )
    emp_res = await db.execute(emp_stmt)
    if not emp_res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Training assignment not found")

    # Determine permissions
    caller_employee_id = await get_employee_id_for_user(db, caller_user_id, company_id)
    is_owner = caller_employee_id == assignment.employee_id
    is_assigner = assignment.assigned_by == caller_user_id
    is_manager = caller_role in {"manager", "hr_admin", "it_admin", "executive"}

    if not (is_owner or is_assigner or is_manager):
        raise HTTPException(status_code=403, detail="Access denied")

    # Validate state transitions
    valid_transitions = {
        "assigned": ["in_progress", "cancelled"],
        "in_progress": ["completed", "cancelled"],
        "completed": [],
        "cancelled": [],
    }

    if body.status and body.status != assignment.status:
        if body.status not in valid_transitions.get(assignment.status, []):
            raise HTTPException(
                status_code=409,
                detail=f"Invalid status transition from {assignment.status} to {body.status}",
            )
        # Only assigners and managers can change status
        if not (is_assigner or is_manager):
            raise HTTPException(status_code=403, detail="Only assigner or manager can change status")

    # Progress updates: owner can update, manager can update
    if body.progress is not None:
        if not (is_owner or is_manager):
            raise HTTPException(status_code=403, detail="Only employee or manager can update progress")
        assignment.progress = body.progress
        if body.progress >= 100 and assignment.status != "completed":
            assignment.status = "completed"
    if body.due_date:
        if not (is_assigner or is_manager):
            raise HTTPException(status_code=403, detail="Only assigner or manager can update due date")
        assignment.due_date = body.due_date
    if body.notes is not None:
        if not (is_assigner or is_manager):
            raise HTTPException(status_code=403, detail="Only assigner or manager can update notes")
        assignment.notes = body.notes

    if body.status:
        assignment.status = body.status

    assignment.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(assignment)

    # TODO: Add audit log entry

    return APIResponse[TrainingAssignmentResponse](
        success=True,
        message="Training assignment updated successfully.",
        data=TrainingAssignmentResponse(
            id=assignment.id,
            employee_id=assignment.employee_id,
            training_id=assignment.training_id,
            assigned_by=assignment.assigned_by,
            assigned_at=assignment.assigned_at,
            due_date=assignment.due_date,
            priority=assignment.priority,
            status=assignment.status,
            progress=assignment.progress,
            notes=assignment.notes,
            review_id=assignment.review_id,
            created_at=assignment.created_at,
            updated_at=assignment.updated_at,
        ),
        errors=None,
    )


@router.get(
    "/feedback",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[List[FeedbackResponse]],
    summary="List performance feedback",
)
async def list_feedback(
    employee_id: Optional[uuid.UUID] = None,
    review_id: Optional[uuid.UUID] = None,
    feedback_type: Optional[str] = None,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[List[FeedbackResponse]]:
    """List performance feedback with proper access control."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    # Build base query
    stmt = select(PerformanceFeedback).where(
        PerformanceFeedback.company_id == company_id,
    )

    # Apply filters
    if employee_id:
        # Validate access to employee
        await validate_employee_access(db, employee_id, company_id, caller_user_id, caller_role)
        stmt = stmt.where(PerformanceFeedback.employee_id == employee_id)
    else:
        # Scope to visible employees based on role
        if caller_role in {"hr_admin", "it_admin", "executive"}:
            pass  # Full access
        else:
            caller_employee_id = await get_employee_id_for_user(db, caller_user_id, company_id)
            if caller_role == "manager":
                # Manager sees feedback for their team
                mgr_stmt = select(Manager.id).where(
                    Manager.user_id == caller_user_id,
                    Manager.company_id == company_id,
                    Manager.is_deleted == False,
                )
                mgr_res = await db.execute(mgr_stmt)
                manager_ids = {row[0] for row in mgr_res.all()}

                dept_stmt = select(Department.id).where(
                    Department.company_id == company_id,
                    Department.manager_id == caller_user_id,
                    Department.is_deleted == False,
                )
                dept_res = await db.execute(dept_stmt)
                dept_ids = {row[0] for row in dept_res.all()}

                team_filters = []
                if manager_ids:
                    team_filters.append(Employee.reporting_manager_id.in_(manager_ids))
                    team_filters.append(Employee.manager_id.in_(manager_ids))
                if dept_ids:
                    team_filters.append(Employee.department_id.in_(dept_ids))

                if team_filters:
                    team_stmt = select(Employee.id).where(
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,
                        or_(*team_filters),
                    )
                    team_res = await db.execute(team_stmt)
                    team_emp_ids = {row[0] for row in team_res.all()}
                    visible_ids = team_emp_ids | {caller_employee_id}
                else:
                    visible_ids = {caller_employee_id}
            else:
                # Employee only sees feedback about themselves (non-confidential)
                visible_ids = {caller_employee_id}

            stmt = stmt.where(PerformanceFeedback.employee_id.in_(visible_ids))

    if review_id:
        stmt = stmt.where(PerformanceFeedback.review_id == review_id)
    if feedback_type:
        stmt = stmt.where(PerformanceFeedback.feedback_type == feedback_type)

    # Filter confidential feedback - employees cannot see confidential feedback about others
    if caller_role not in {"hr_admin", "it_admin", "executive"}:
        caller_employee_id = await get_employee_id_for_user(db, caller_user_id, company_id)
        stmt = stmt.where(
            or_(
                PerformanceFeedback.confidential == False,
                PerformanceFeedback.author_id == caller_user_id,
                PerformanceFeedback.employee_id == caller_employee_id,
            )
        )

    stmt = stmt.order_by(PerformanceFeedback.created_at.desc())
    res = await db.execute(stmt)
    feedback_list = res.scalars().all()

    return APIResponse[List[FeedbackResponse]](
        success=True,
        message="Feedback retrieved successfully.",
        data=[
            FeedbackResponse(
                id=f.id,
                employee_id=f.employee_id,
                review_id=f.review_id,
                author_id=f.author_id,
                feedback_type=f.feedback_type,
                rating=f.rating,
                strengths=f.strengths,
                improvement_areas=f.improvement_areas,
                comments=f.comments,
                confidential=f.confidential,
                created_at=f.created_at,
                updated_at=f.updated_at,
            )
            for f in feedback_list
        ],
        errors=None,
    )


@router.get(
    "/rewards",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[List[RewardResponse]],
    summary="List performance rewards",
)
async def list_rewards(
    employee_id: Optional[uuid.UUID] = None,
    review_id: Optional[uuid.UUID] = None,
    approved_only: bool = False,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[List[RewardResponse]]:
    """List performance rewards with proper access control."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    stmt = select(PerformanceReward).where(
        PerformanceReward.company_id == company_id,
    )

    if employee_id:
        await validate_employee_access(db, employee_id, company_id, caller_user_id, caller_role)
        stmt = stmt.where(PerformanceReward.employee_id == employee_id)
    else:
        if caller_role in {"hr_admin", "it_admin", "executive", "finance_admin"}:
            pass  # Full access
        else:
            caller_employee_id = await get_employee_id_for_user(db, caller_user_id, company_id)
            if caller_role == "manager":
                mgr_stmt = select(Manager.id).where(
                    Manager.user_id == caller_user_id,
                    Manager.company_id == company_id,
                    Manager.is_deleted == False,
                )
                mgr_res = await db.execute(mgr_stmt)
                manager_ids = {row[0] for row in mgr_res.all()}

                dept_stmt = select(Department.id).where(
                    Department.company_id == company_id,
                    Department.manager_id == caller_user_id,
                    Department.is_deleted == False,
                )
                dept_res = await db.execute(dept_stmt)
                dept_ids = {row[0] for row in dept_res.all()}

                team_filters = []
                if manager_ids:
                    team_filters.append(Employee.reporting_manager_id.in_(manager_ids))
                    team_filters.append(Employee.manager_id.in_(manager_ids))
                if dept_ids:
                    team_filters.append(Employee.department_id.in_(dept_ids))

                if team_filters:
                    team_stmt = select(Employee.id).where(
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,
                        or_(*team_filters),
                    )
                    team_res = await db.execute(team_stmt)
                    team_emp_ids = {row[0] for row in team_res.all()}
                    visible_ids = team_emp_ids | {caller_employee_id}
                else:
                    visible_ids = {caller_employee_id}
            else:
                visible_ids = {caller_employee_id}
            stmt = stmt.where(PerformanceReward.employee_id.in_(visible_ids))

    if review_id:
        stmt = stmt.where(PerformanceReward.review_id == review_id)
    if approved_only:
        stmt = stmt.where(PerformanceReward.approved == True)

    stmt = stmt.order_by(PerformanceReward.created_at.desc())
    res = await db.execute(stmt)
    rewards_list = res.scalars().all()

    return APIResponse[List[RewardResponse]](
        success=True,
        message="Rewards retrieved successfully.",
        data=[
            RewardResponse(
                id=r.id,
                employee_id=r.employee_id,
                review_id=r.review_id,
                title=r.title,
                description=r.description,
                reward_type=r.reward_type,
                monetary_value=r.monetary_value,
                effective_date=r.effective_date,
                approval_required=r.approval_required,
                approved=r.approved,
                approved_by=r.approved_by,
                approved_at=r.approved_at,
                created_at=r.created_at,
                updated_at=r.updated_at,
            )
            for r in rewards_list
        ],
        errors=None,
    )


@router.get(
    "/training/assignments",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[List[TrainingAssignmentResponse]],
    summary="List training assignments",
)
async def list_training_assignments(
    employee_id: Optional[uuid.UUID] = None,
    training_id: Optional[uuid.UUID] = None,
    status_filter: Optional[str] = None,
    claims: Annotated[dict, Depends(get_current_user_claims)] = None,
    db: Annotated[AsyncSession, Depends(get_db_session)] = None,
) -> APIResponse[List[TrainingAssignmentResponse]]:
    """List training assignments with proper access control."""
    reject_super_admin_operational_access(claims)
    company_id = get_company_id(claims)
    caller_user_id = get_user_id(claims)
    caller_role = normalize_operational_role(claims)

    stmt = select(TrainingAssignment).where(
        TrainingAssignment.company_id == company_id,
    )

    if employee_id:
        await validate_employee_access(db, employee_id, company_id, caller_user_id, caller_role)
        stmt = stmt.where(TrainingAssignment.employee_id == employee_id)
    else:
        if caller_role in {"hr_admin", "it_admin", "executive"}:
            pass
        else:
            caller_employee_id = await get_employee_id_for_user(db, caller_user_id, company_id)
            if caller_role == "manager":
                mgr_stmt = select(Manager.id).where(
                    Manager.user_id == caller_user_id,
                    Manager.company_id == company_id,
                    Manager.is_deleted == False,
                )
                mgr_res = await db.execute(mgr_stmt)
                manager_ids = {row[0] for row in mgr_res.all()}

                dept_stmt = select(Department.id).where(
                    Department.company_id == company_id,
                    Department.manager_id == caller_user_id,
                    Department.is_deleted == False,
                )
                dept_res = await db.execute(dept_stmt)
                dept_ids = {row[0] for row in dept_res.all()}

                team_filters = []
                if manager_ids:
                    team_filters.append(Employee.reporting_manager_id.in_(manager_ids))
                    team_filters.append(Employee.manager_id.in_(manager_ids))
                if dept_ids:
                    team_filters.append(Employee.department_id.in_(dept_ids))

                if team_filters:
                    team_stmt = select(Employee.id).where(
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,
                        or_(*team_filters),
                    )
                    team_res = await db.execute(team_stmt)
                    team_emp_ids = {row[0] for row in team_res.all()}
                    visible_ids = team_emp_ids | {caller_employee_id}
                else:
                    visible_ids = {caller_employee_id}
            else:
                visible_ids = {caller_employee_id}
            stmt = stmt.where(TrainingAssignment.employee_id.in_(visible_ids))

    if training_id:
        stmt = stmt.where(TrainingAssignment.training_id == training_id)
    if status_filter:
        stmt = stmt.where(TrainingAssignment.status == status_filter)

    stmt = stmt.order_by(TrainingAssignment.created_at.desc())
    res = await db.execute(stmt)
    assignments = res.scalars().all()

    return APIResponse[List[TrainingAssignmentResponse]](
        success=True,
        message="Training assignments retrieved successfully.",
        data=[
            TrainingAssignmentResponse(
                id=a.id,
                employee_id=a.employee_id,
                training_id=a.training_id,
                assigned_by=a.assigned_by,
                assigned_at=a.assigned_at,
                due_date=a.due_date,
                priority=a.priority,
                status=a.status,
                progress=a.progress,
                notes=a.notes,
                review_id=a.review_id,
                created_at=a.created_at,
                updated_at=a.updated_at,
            )
            for a in assignments
        ],
        errors=None,
    )