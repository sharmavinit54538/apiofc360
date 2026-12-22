"""FastAPI router for Travel Request Management."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Depends, Query, status, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, or_, func, and_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.rbac import (
    ADMIN_ROLES,
    EXECUTIVE_ROLES,
    RoleEnum,
    require_admin_or_manager,
    require_employee_or_above,
)
from app.db.database import get_db_session
from app.middleware.auth import get_current_company, get_current_employee, get_current_user_claims
from app.models.company import Company
from app.models.employee import Employee
from app.models.travel import TravelRequest
from app.repositories.employee_repository import EmployeeRepository
from app.schemas.auth import APIResponse

router = APIRouter(
    prefix="/travel",
    tags=["Travel Management"],
    dependencies=[Depends(require_employee_or_above)],
)

# Travel status workflow definition
TRAVEL_STATUS_WORKFLOW = {
    "draft": ["manager-review", "cancelled"],
    "manager-review": ["hr-review", "finance-review", "approved", "rejected", "draft"],
    "hr-review": ["finance-review", "approved", "rejected", "manager-review"],
    "finance-review": ["approved", "rejected", "hr-review"],
    "approved": ["rejected"],
    "rejected": ["draft", "manager-review"],
    "cancelled": ["draft", "manager-review"],
}

# Stage-specific approver roles
STAGE_APPROVER_ROLES = {
    "manager-review": {RoleEnum.MANAGER.value, RoleEnum.HR_ADMIN.value, RoleEnum.EXECUTIVE.value},
    "hr-review": {RoleEnum.HR_ADMIN.value, RoleEnum.EXECUTIVE.value},
    "finance-review": {RoleEnum.HR_ADMIN.value, RoleEnum.EXECUTIVE.value, "finance"},
    "approved": {RoleEnum.HR_ADMIN.value, RoleEnum.EXECUTIVE.value, RoleEnum.MANAGER.value, "finance"},
    "rejected": {RoleEnum.MANAGER.value, RoleEnum.HR_ADMIN.value, RoleEnum.EXECUTIVE.value, "finance"},
}


def _normalize_travel_role(raw_role: Optional[str]) -> str:
    """Normalize role claim to canonical RoleEnum value (preserving 'finance')."""
    role = (raw_role or "").lower().strip()
    if role == "finance":
        return "finance"
    normalized = RoleEnum.from_str(role)
    return normalized.value if normalized else role


def _is_privileged_travel_creator(raw_role: Optional[str]) -> bool:
    """Return True if role can create travel requests on behalf of other employees."""
    raw = (raw_role or "").lower().strip()
    if raw == RoleEnum.SUPER_ADMIN.value:
        return False
    norm = _normalize_travel_role(raw_role)
    return (
        norm in {RoleEnum.HR_ADMIN.value, RoleEnum.EXECUTIVE.value, RoleEnum.IT_ADMIN.value}
        or raw in (ADMIN_ROLES | EXECUTIVE_ROLES) - {RoleEnum.SUPER_ADMIN.value}
    )

# ---------------- Pydantic Schemas ----------------
class TravelRequestCreate(BaseModel):
    type: str = Field("domestic", description="domestic | international")
    purpose: str
    destination: str
    travel_date: date
    return_date: date
    budget: Decimal = Field(default=0.00)
    currency: str = "INR"
    hotel: Optional[str] = None
    transportation: Optional[str] = None
    employee_id: Optional[str] = None
    employee_name: Optional[str] = None
    status: Optional[str] = None
    submit: Optional[bool] = None

class TravelRequestUpdate(BaseModel):
    type: Optional[str] = None
    purpose: Optional[str] = None
    destination: Optional[str] = None
    travel_date: Optional[date] = None
    return_date: Optional[date] = None
    budget: Optional[Decimal] = None
    currency: Optional[str] = None
    hotel: Optional[str] = None
    transportation: Optional[str] = None

class AdvanceRequest(BaseModel):
    stage: Optional[str] = None
    status: Optional[str] = None
    note: Optional[str] = None
    reason: Optional[str] = None

    def resolved_stage(self) -> str:
        val = (self.stage or self.status or "").strip().lower()
        if not val:
            raise HTTPException(status_code=400, detail="Target stage is required.")
        return val

    def resolved_note(self) -> Optional[str]:
        return self.note or self.reason

class TravelRequestResponse(BaseModel):
    id: uuid.UUID
    employee_id: uuid.UUID
    employee_name: str
    type: str
    purpose: str
    destination: str
    travel_date: date
    return_date: date
    budget: float
    currency: str
    status: str
    hotel: Optional[str] = None
    transportation: Optional[str] = None
    history: Optional[List[Dict[str, Any]]] = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(cls, travel: TravelRequest) -> "TravelRequestResponse":
        emp_name = "Unknown Employee"
        if travel.employee:
            emp_name = f"{travel.employee.first_name} {travel.employee.last_name}".strip()

        return cls(
            id=travel.id,
            employee_id=travel.employee_id,
            employee_name=emp_name,
            type=travel.type,
            purpose=travel.purpose,
            destination=travel.destination,
            travel_date=travel.travel_date,
            return_date=travel.return_date,
            budget=float(travel.budget),
            currency=travel.currency,
            status=travel.status,
            hotel=travel.hotel,
            transportation=travel.transportation,
            history=travel.history,
            created_at=travel.created_at,
            updated_at=travel.updated_at
        )

class TravelStatsResponse(BaseModel):
    total: int
    pending: int
    approved: int
    budget: float


# ---------------- Helper Functions ----------------
async def _get_current_employee_id(claims: dict, db: AsyncSession) -> uuid.UUID:
    """Resolve current employee ID from logged-in user claims."""
    user_id_raw = claims.get("sub")
    if not user_id_raw:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid user association.")

    user_id = uuid.UUID(str(user_id_raw))
    from app.repositories.employee_repository import EmployeeRepository
    emp_repo = EmployeeRepository(db)
    employee = await emp_repo.get_by_user_id(user_id)
    if not employee:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee profile not found.")
    return employee.id


async def _get_current_company_id(claims: dict) -> uuid.UUID:
    """Resolve current company ID from claims."""
    company_id_raw = claims.get("company_id")
    if not company_id_raw:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User account is not associated with a company.")
    return uuid.UUID(str(company_id_raw))


def _validate_travel_status_transition(current_status: str, new_status: str) -> bool:
    """Validate if status transition is allowed per workflow."""
    allowed = TRAVEL_STATUS_WORKFLOW.get(current_status, [])
    return new_status in allowed


def _validate_approver_authority(role: str, stage: str) -> bool:
    """Validate if role has authority to approve at given stage."""
    allowed_roles = STAGE_APPROVER_ROLES.get(stage, set())
    return role in allowed_roles


async def _get_employee_with_company(db: AsyncSession, employee_id: uuid.UUID, company_id: uuid.UUID) -> Employee | None:
    """Get employee ensuring they belong to the specified company."""
    stmt = select(Employee).where(
        and_(
            Employee.id == employee_id,
            Employee.company_id == company_id,
            Employee.is_deleted == False
        )
    )
    res = await db.execute(stmt)
    return res.scalar_one_or_none()


async def _check_reporting_relationship(
    db: AsyncSession,
    manager_employee_id: Optional[uuid.UUID],
    target_employee_id: uuid.UUID,
    company_id: Optional[uuid.UUID] = None,
    manager_user_id: Optional[uuid.UUID] = None,
) -> bool:
    """Check if manager is in the reporting chain or authorized team of target_employee_id."""
    if manager_employee_id is not None:
        current_id: Optional[uuid.UUID] = target_employee_id
        visited: set[uuid.UUID] = set()
        while current_id and current_id not in visited:
            visited.add(current_id)
            stmt = select(Employee.reporting_manager_id, Employee.manager_id).where(Employee.id == current_id)
            res = await db.execute(stmt)
            row = res.first()
            if not row:
                break
            rep_mgr_id, mgr_id = row[0], row[1]
            if rep_mgr_id == manager_employee_id or mgr_id == manager_employee_id:
                return True
            current_id = rep_mgr_id or mgr_id

    if company_id is not None and manager_user_id is not None:
        from app.attendance.services.roster_rbac import get_authorized_manager_employee_ids
        team_ids = await get_authorized_manager_employee_ids(db, company_id, manager_user_id)
        if team_ids and target_employee_id in team_ids:
            return True
    return False


async def _resolve_optional_current_employee(claims: dict, db: AsyncSession) -> Optional[Employee]:
    """Resolve current Employee if one exists for claims['sub'], without failing if absent."""
    user_id_raw = claims.get("sub")
    if not user_id_raw:
        return None
    try:
        user_id = uuid.UUID(str(user_id_raw))
    except ValueError:
        return None
    return await EmployeeRepository(db).get_by_user_id(user_id)


async def _resolve_target_employee_for_create(
    db: AsyncSession,
    company_id: uuid.UUID,
    employee_id_input: Optional[str],
    employee_name_input: Optional[str],
) -> Employee:
    """Resolve a target employee in the same company by UUID, employee_id code, or full name."""
    emp: Optional[Employee] = None
    if employee_id_input and employee_id_input.strip():
        raw_id = employee_id_input.strip()
        try:
            emp_uuid = uuid.UUID(raw_id)
            emp = await _get_employee_with_company(db, emp_uuid, company_id)
        except ValueError:
            emp = None
        if emp is None:
            stmt = select(Employee).where(
                and_(
                    Employee.employee_id == raw_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                )
            )
            emp = (await db.execute(stmt)).scalar_one_or_none()
        if emp is None:
            raise HTTPException(status_code=404, detail="Target employee not found in company.")
        return emp

    if employee_name_input and employee_name_input.strip():
        target_name = " ".join(employee_name_input.strip().lower().split())
        full_name_expr = func.lower(func.trim(func.concat(Employee.first_name, " ", Employee.last_name)))
        stmt = select(Employee).where(
            and_(
                Employee.company_id == company_id,
                Employee.is_deleted == False,
                full_name_expr == target_name,
            )
        )
        matches = (await db.execute(stmt)).scalars().all()
        if not matches:
            stmt_like = select(Employee).where(
                and_(
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                    full_name_expr.like(f"%{target_name}%"),
                )
            )
            matches = (await db.execute(stmt_like)).scalars().all()
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise HTTPException(
                status_code=400,
                detail=f"Multiple employees match '{employee_name_input.strip()}'. Please specify employee_id.",
            )
        raise HTTPException(
            status_code=404,
            detail=f"Employee '{employee_name_input.strip()}' not found in company.",
        )

    raise HTTPException(status_code=400, detail="Employee identifier is required.")


# ---------------- API Endpoints ----------------

@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[List[TravelRequestResponse]],
    summary="List all travel requests with filtering and searching"
)
async def list_travel_requests(
    status_filter: Optional[str] = Query(None, alias="status"),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=100),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    current_employee: Employee = Depends(get_current_employee),
    current_company: Company = Depends(get_current_company),
) -> APIResponse[List[TravelRequestResponse]]:
    company_id = current_company.id
    user_role = (claims.get("role") or "").lower().strip()

    # Base query - tenant isolated
    stmt = select(TravelRequest).join(Employee).options(
        selectinload(TravelRequest.employee)
    ).where(Employee.company_id == company_id)

    # Employee can only see their own requests
    if user_role == RoleEnum.EMPLOYEE.value:
        stmt = stmt.where(TravelRequest.employee_id == current_employee.id)
    # Manager can see their team's requests
    elif user_role == RoleEnum.MANAGER.value:
        # Get all direct and indirect reports
        from app.repositories.employee_repository import EmployeeRepository
        emp_repo = EmployeeRepository(db)
        # For now, allow manager to see all in company - can be refined with team hierarchy
        pass
    # HR Admin and Executive can see all in company
    # Super Admin should not automatically see cross-tenant data

    if status_filter and status_filter != "all":
        stmt = stmt.where(TravelRequest.status == status_filter)

    if search:
        search_term = f"%{search.lower()}%"
        stmt = stmt.where(
            or_(
                func.lower(Employee.first_name).like(search_term),
                func.lower(Employee.last_name).like(search_term),
                func.lower(TravelRequest.destination).like(search_term),
                func.lower(TravelRequest.purpose).like(search_term)
            )
        )

    # Sort and paginate
    stmt = stmt.order_by(TravelRequest.created_at.desc())
    stmt = stmt.offset((page - 1) * limit).limit(limit)

    result = await db.execute(stmt)
    travels = result.scalars().all()

    data = [TravelRequestResponse.from_orm_model(t) for t in travels]
    return APIResponse[List[TravelRequestResponse]](
        success=True,
        message="Travel requests retrieved successfully.",
        data=data
    )


@router.get(
    "/stats",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[TravelStatsResponse],
    summary="Get travel request summary statistics"
)
async def get_travel_stats(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    current_company: Company = Depends(get_current_company),
) -> APIResponse[TravelStatsResponse]:
    company_id = current_company.id
    user_role = (claims.get("role") or "").lower().strip()

    # Base queries - tenant isolated
    base_join = select(TravelRequest).join(Employee).where(Employee.company_id == company_id)

    # Employee only sees their own stats
    if user_role == RoleEnum.EMPLOYEE.value:
        current_employee = await _get_current_employee_id(claims, db)
        base_join = base_join.where(TravelRequest.employee_id == current_employee)

    # Total count
    total_stmt = select(func.count()).select_from(base_join.subquery())
    total_res = await db.execute(total_stmt)
    total = total_res.scalar() or 0

    # Pending approval count
    pending_stmt = select(func.count()).select_from(
        base_join.where(~TravelRequest.status.in_(["approved", "rejected", "draft", "cancelled"])).subquery()
    )
    pending_res = await db.execute(pending_stmt)
    pending = pending_res.scalar() or 0

    # Approved count
    approved_stmt = select(func.count()).select_from(
        base_join.where(TravelRequest.status == "approved").subquery()
    )
    approved_res = await db.execute(approved_stmt)
    approved = approved_res.scalar() or 0

    # Budget sum for approved
    budget_stmt = select(func.sum(TravelRequest.budget)).select_from(
        base_join.where(TravelRequest.status == "approved").subquery()
    )
    budget_res = await db.execute(budget_stmt)
    budget = float(budget_res.scalar() or 0.0)

    data = TravelStatsResponse(
        total=total,
        pending=pending,
        approved=approved,
        budget=budget
    )
    return APIResponse[TravelStatsResponse](
        success=True,
        message="Travel statistics retrieved successfully.",
        data=data
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[TravelRequestResponse],
    summary="Create a new travel request"
)
async def create_travel_request(
    body: TravelRequestCreate,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    current_company: Company = Depends(get_current_company),
) -> APIResponse[TravelRequestResponse]:
    company_id = current_company.id
    user_role = _normalize_travel_role(claims.get("role"))
    current_employee = await _resolve_optional_current_employee(claims, db)

    # Validate travel type
    if body.type not in ("domestic", "international"):
        raise HTTPException(status_code=400, detail="Travel type must be 'domestic' or 'international'.")

    # Validate dates
    if body.travel_date > body.return_date:
        raise HTTPException(status_code=400, detail="Travel date cannot be after return date.")
    if body.travel_date < date.today():
        raise HTTPException(status_code=400, detail="Travel date cannot be in the past.")

    # Validate budget
    if body.budget < 0:
        raise HTTPException(status_code=400, detail="Budget cannot be negative.")

    # Resolve target employee (respecting employee_id / employee_name for HR Admin / Executive / Manager)
    has_target_override = bool(
        (body.employee_id and body.employee_id.strip())
        or (body.employee_name and body.employee_name.strip())
    )
    if has_target_override:
        if _is_privileged_travel_creator(claims.get("role")):
            target_employee = await _resolve_target_employee_for_create(
                db, company_id, body.employee_id, body.employee_name
            )
        elif user_role == RoleEnum.MANAGER.value:
            target_employee = await _resolve_target_employee_for_create(
                db, company_id, body.employee_id, body.employee_name
            )
            is_self = current_employee is not None and target_employee.id == current_employee.id
            if not is_self:
                manager_user_id = uuid.UUID(str(claims["sub"])) if claims.get("sub") else None
                in_team = await _check_reporting_relationship(
                    db,
                    current_employee.id if current_employee else None,
                    target_employee.id,
                    company_id=company_id,
                    manager_user_id=manager_user_id,
                )
                if not in_team:
                    raise HTTPException(
                        status_code=403,
                        detail="Managers can only create travel requests for themselves or their team.",
                    )
        else:
            if current_employee is None:
                raise HTTPException(status_code=404, detail="Employee profile not found for current user.")
            own_full_name = f"{current_employee.first_name} {current_employee.last_name}".strip().lower()
            id_mismatch = bool(
                body.employee_id
                and body.employee_id.strip() not in {str(current_employee.id), current_employee.employee_id}
            )
            name_mismatch = bool(
                body.employee_name
                and " ".join(body.employee_name.strip().lower().split()) != " ".join(own_full_name.split())
            )
            if id_mismatch or name_mismatch:
                raise HTTPException(status_code=403, detail="Employees can only create travel requests for themselves.")
            target_employee = current_employee
    else:
        if current_employee is None:
            raise HTTPException(status_code=404, detail="Employee profile not found for current user.")
        target_employee = current_employee

    # Resolve initial status: default to 'manager-review' when submitted, 'draft' only if explicitly requested
    if body.submit is False:
        initial_status = "draft"
    elif body.status and body.status.strip():
        raw_status = body.status.strip().lower()
        if raw_status in ("submitted", "pending", "manager-review"):
            initial_status = "manager-review"
        elif raw_status == "draft":
            initial_status = "draft"
        else:
            raise HTTPException(
                status_code=400,
                detail="Initial status must be 'manager-review' or 'draft'.",
            )
    else:
        initial_status = "manager-review"

    actor_id = str(current_employee.id) if current_employee else str(claims.get("sub") or "")
    actor_name = (
        f"{current_employee.first_name} {current_employee.last_name}".strip()
        if current_employee
        else str(claims.get("name") or claims.get("email") or "Admin")
    )

    db_travel = TravelRequest(
        employee_id=target_employee.id,
        type=body.type,
        purpose=body.purpose,
        destination=body.destination,
        travel_date=body.travel_date,
        return_date=body.return_date,
        budget=body.budget,
        currency=body.currency,
        hotel=body.hotel,
        transportation=body.transportation,
        status=initial_status,
        history=[{
            "stage": initial_status,
            "at": datetime.now().isoformat(),
            "actor_id": actor_id,
            "actor_name": actor_name,
            "actor_role": user_role,
            "note": "Submitted travel request" if initial_status == "manager-review" else "Created travel request"
        }]
    )

    db.add(db_travel)
    await db.commit()

    # Eager load the employee relationship
    stmt = select(TravelRequest).options(
        selectinload(TravelRequest.employee)
    ).where(TravelRequest.id == db_travel.id)

    res = await db.execute(stmt)
    refreshed_travel = res.scalar_one()

    return APIResponse[TravelRequestResponse](
        success=True,
        message="Travel request created successfully.",
        data=TravelRequestResponse.from_orm_model(refreshed_travel)
    )


@router.put(
    "/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[TravelRequestResponse],
    summary="Update travel request details (only allowed in draft or rejected state)"
)
async def update_travel_request(
    id: uuid.UUID,
    body: TravelRequestUpdate,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    current_employee: Employee = Depends(get_current_employee),
    current_company: Company = Depends(get_current_company),
) -> APIResponse[TravelRequestResponse]:
    company_id = current_company.id

    # Fetch with tenant isolation
    stmt = select(TravelRequest).join(Employee).where(
        and_(
            TravelRequest.id == id,
            Employee.company_id == company_id
        )
    ).options(selectinload(TravelRequest.employee))
    res = await db.execute(stmt)
    travel = res.scalar_one_or_none()
    if not travel:
        raise HTTPException(status_code=404, detail="Travel request not found.")

    # Authorization: Only owner can update in draft/rejected state
    if travel.employee_id != current_employee.id:
        raise HTTPException(status_code=403, detail="Not authorized to update this travel request.")

    # Only allow updates in editable states
    if travel.status not in ("draft", "rejected", "cancelled"):
        raise HTTPException(status_code=403, detail=f"Cannot update travel request in '{travel.status}' state.")

    # Validate and apply updates
    if body.type is not None:
        if body.type not in ("domestic", "international"):
            raise HTTPException(status_code=400, detail="Travel type must be 'domestic' or 'international'.")
        travel.type = body.type
    if body.purpose is not None:
        travel.purpose = body.purpose
    if body.destination is not None:
        travel.destination = body.destination
    if body.travel_date is not None:
        travel.travel_date = body.travel_date
    if body.return_date is not None:
        travel.return_date = body.return_date
    if body.budget is not None:
        if body.budget < 0:
            raise HTTPException(status_code=400, detail="Budget cannot be negative.")
        travel.budget = body.budget
    if body.currency is not None:
        travel.currency = body.currency
    if body.hotel is not None:
        travel.hotel = body.hotel
    if body.transportation is not None:
        travel.transportation = body.transportation

    # Validate dates
    if travel.travel_date > travel.return_date:
        raise HTTPException(status_code=400, detail="Travel date cannot be after return date.")
    if travel.travel_date < date.today() and travel.status == "draft":
        raise HTTPException(status_code=400, detail="Travel date cannot be in the past for draft requests.")

    await db.commit()

    # Reload with employee
    stmt = select(TravelRequest).options(
        selectinload(TravelRequest.employee)
    ).where(TravelRequest.id == id)
    res = await db.execute(stmt)
    refreshed_travel = res.scalar_one()

    return APIResponse[TravelRequestResponse](
        success=True,
        message="Travel request updated successfully.",
        data=TravelRequestResponse.from_orm_model(refreshed_travel)
    )


@router.post(
    "/{id}/advance",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[TravelRequestResponse],
    summary="Advance travel request to the next workflow stage"
)
async def advance_travel_request(
    id: uuid.UUID,
    body: AdvanceRequest,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    current_company: Company = Depends(get_current_company),
) -> APIResponse[TravelRequestResponse]:
    company_id = current_company.id
    user_role = _normalize_travel_role(claims.get("role"))
    current_employee = await _resolve_optional_current_employee(claims, db)
    target_stage = body.resolved_stage()
    note_text = body.resolved_note()

    # Fetch with tenant isolation
    stmt = select(TravelRequest).join(Employee).where(
        and_(
            TravelRequest.id == id,
            Employee.company_id == company_id
        )
    ).options(selectinload(TravelRequest.employee))
    res = await db.execute(stmt)
    travel = res.scalar_one_or_none()
    if not travel:
        raise HTTPException(status_code=404, detail="Travel request not found.")

    if not _validate_travel_status_transition(travel.status, target_stage):
        raise HTTPException(status_code=400, detail=f"Invalid status transition from '{travel.status}' to '{target_stage}'.")

    is_owner = current_employee is not None and travel.employee_id == current_employee.id
    owner_transition = (travel.status, target_stage) in {
        ("draft", "manager-review"), ("draft", "cancelled"),
        ("rejected", "draft"), ("rejected", "manager-review"),
        ("cancelled", "draft"), ("cancelled", "manager-review"),
    }
    if is_owner:
        if not owner_transition:
            raise HTTPException(status_code=403, detail="Cannot approve your own travel request.")
    else:
        # Authority belongs to the stage being reviewed, not the destination stage.
        review_stage = travel.status if travel.status in STAGE_APPROVER_ROLES else "manager-review"
        if not _validate_approver_authority(user_role, review_stage):
            raise HTTPException(status_code=403, detail="Role cannot review the current travel stage.")
        if user_role == RoleEnum.MANAGER.value:
            manager_user_id = uuid.UUID(str(claims["sub"])) if claims.get("sub") else None
            in_team = await _check_reporting_relationship(
                db,
                current_employee.id if current_employee else None,
                travel.employee_id,
                company_id=company_id,
                manager_user_id=manager_user_id,
            )
            if not in_team:
                raise HTTPException(status_code=403, detail="Only the reporting manager can review this request.")

    actor_id = str(current_employee.id) if current_employee else str(claims.get("sub") or "")
    actor_name = (
        f"{current_employee.first_name} {current_employee.last_name}".strip()
        if current_employee
        else str(claims.get("name") or claims.get("email") or "Admin")
    )

    # Apply transition
    travel.status = target_stage
    hist = list(travel.history or [])
    hist.append({
        "stage": target_stage,
        "at": datetime.now().isoformat(),
        "actor_id": actor_id,
        "actor_name": actor_name,
        "actor_role": user_role,
        "note": note_text or f"Advanced to {target_stage}"
    })
    travel.history = hist

    await db.commit()

    # Reload with employee
    stmt = select(TravelRequest).options(
        selectinload(TravelRequest.employee)
    ).where(TravelRequest.id == id)
    res = await db.execute(stmt)
    refreshed_travel = res.scalar_one()

    return APIResponse[TravelRequestResponse](
        success=True,
        message=f"Travel request transitioned to {target_stage}.",
        data=TravelRequestResponse.from_orm_model(refreshed_travel)
    )


@router.post(
    "/{id}/stage",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[TravelRequestResponse],
    summary="Transition travel request workflow stage"
)
async def stage_travel_request(
    id: uuid.UUID,
    body: AdvanceRequest,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    current_company: Company = Depends(get_current_company),
) -> APIResponse[TravelRequestResponse]:
    return await advance_travel_request(
        id=id,
        body=body,
        claims=claims,
        db=db,
        current_company=current_company,
    )


@router.delete(
    "/{id}",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Delete a travel request (only allowed in draft state by owner)"
)
async def delete_travel_request(
    id: uuid.UUID,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db_session),
    current_employee: Employee = Depends(get_current_employee),
    current_company: Company = Depends(get_current_company),
) -> APIResponse[None]:
    company_id = current_company.id

    # Fetch with tenant isolation
    stmt = select(TravelRequest).join(Employee).where(
        and_(
            TravelRequest.id == id,
            Employee.company_id == company_id
        )
    )
    res = await db.execute(stmt)
    travel = res.scalar_one_or_none()
    if not travel:
        raise HTTPException(status_code=404, detail="Travel request not found.")

    # Authorization: Only owner can delete in draft state
    if travel.employee_id != current_employee.id:
        raise HTTPException(status_code=403, detail="Not authorized to delete this travel request.")

    if travel.status != "draft":
        raise HTTPException(status_code=403, detail="Only draft travel requests can be deleted.")

    await db.delete(travel)
    await db.commit()

    return APIResponse[None](
        success=True,
        message="Travel request deleted successfully.",
        data=None
    )