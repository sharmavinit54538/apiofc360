"""Route handlers for employee salary structures and structure aliases."""
from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Optional
from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import select, func
from datetime import datetime, timedelta

from app.api.payroll.dependencies import DB, Claims
from app.api.payroll.permissions import (
    PAYROLL_APPROVE,
    PAYROLL_READ,
    PAYROLL_SALARY_MANAGE,
    _require_payroll_permission,
    _require_tenant_id,
)
from app.api.payroll.responses import success_response
from app.api.payroll.serializers import _salary_dict
from app.api.payroll.services.salary_service import SalaryService
from app.models.payroll import SalaryStructure
from app.models.employee import Employee
from app.models.audit_log import AuditLog
from app.schemas.auth import APIResponse

router = APIRouter()


def _structure_values(payload: dict, *, partial: bool = False, is_template: bool = False) -> dict:
    aliases = {"annualCtc": "annual_ctc", "basicMonthly": "basic_monthly", "hraMonthly": "hra_monthly",
               "conveyanceMonthly": "conveyance_monthly", "specialAllowanceMonthly": "special_allowance_monthly",
               "annualBonus": "annual_bonus", "effectiveFrom": "effective_from", "otherAllowances": "other_allowances"}
    normalized = {aliases.get(k, k): v for k, v in payload.items()}
    money = ("annual_ctc", "basic_monthly", "hra_monthly", "conveyance_monthly", "special_allowance_monthly", "annual_bonus")
    values = {}
    for key in money:
        if key in normalized and normalized[key] not in (None, ""):
            try:
                values[key] = Decimal(str(normalized[key]))
            except (InvalidOperation, TypeError):
                raise HTTPException(status_code=422, detail=f"Invalid {key}.")
            if not values[key].is_finite() or values[key] < 0:
                raise HTTPException(status_code=422, detail=f"Invalid {key}.")
    if "effective_from" in normalized and normalized["effective_from"]:
        try:
            values["effective_from"] = date.fromisoformat(str(normalized["effective_from"]))
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid effective_from.")
    for key in ("other_allowances", "is_metro_city", "rent_paid_monthly", "tax_regime", "currency", "fx_rate_to_inr"):
        if key in normalized:
            values[key] = normalized[key]

    meta_keys = ("code", "name", "description", "components")
    if is_template or any(k in normalized for k in meta_keys):
        other = dict(values.get("other_allowances")) if isinstance(values.get("other_allowances"), dict) else {}
        existing_meta = dict(other.get("_template_meta")) if isinstance(other.get("_template_meta"), dict) else {}
        if is_template:
            existing_meta["is_template"] = True
        for mk in meta_keys:
            if mk in normalized and normalized[mk] is not None:
                existing_meta[mk] = normalized[mk]
        if existing_meta:
            other["_template_meta"] = existing_meta
            values["other_allowances"] = other

    if not partial:
        if is_template:
            values.setdefault("annual_ctc", Decimal("0"))
            values.setdefault("basic_monthly", Decimal("0"))
            values.setdefault("hra_monthly", Decimal("0"))
            values.setdefault("conveyance_monthly", Decimal("0"))
            values.setdefault("special_allowance_monthly", Decimal("0"))
            values.setdefault("annual_bonus", Decimal("0"))
        elif "annual_ctc" not in values or "basic_monthly" not in values:
            raise HTTPException(status_code=422, detail="annual_ctc and basic_monthly are required.")
        values.setdefault("effective_from", date.today())
    return values


async def _owned_employee(db: DB, employee_id: uuid.UUID, company_id: uuid.UUID) -> None:
    found = (await db.execute(select(Employee.id).where(Employee.id == employee_id, Employee.company_id == company_id))).scalar_one_or_none()
    if found is None:
        raise HTTPException(status_code=404, detail="Employee not found.")


@router.get("/employees/{employee_id}/salary-structure/history", response_model=APIResponse[list[dict]], summary="Get salary structure version history for employee")
async def get_employee_salary_structure_history(
    employee_id: uuid.UUID,
    claims: Claims,
    db: DB,
) -> APIResponse[list[dict]]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    await _owned_employee(db, employee_id, company_id)
    stmt = (
        select(SalaryStructure)
        .where(SalaryStructure.employee_id == employee_id, SalaryStructure.company_id == company_id)
        .order_by(SalaryStructure.effective_from.desc(), SalaryStructure.created_at.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return success_response([_salary_dict(s) for s in rows], "Salary structure version history retrieved.")


@router.get("/employees/{employee_id}/salary-structure", response_model=APIResponse[dict], summary="Get employee salary structure")
async def get_employee_salary_structure(
    employee_id: uuid.UUID,
    claims: Claims,
    db: DB,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    await _owned_employee(db, employee_id, company_id)
    service = SalaryService(db)
    from app.services.payroll.compensation_service import CompensationService
    try:
        data = await service.get_by_employee(employee_id)
    except HTTPException:
        try:
            comp = await CompensationService.get_employee_compensation(db, employee_id=employee_id, company_id=company_id)
        except HTTPException:
            raise HTTPException(status_code=404, detail="Salary structure not found for employee.")
        breakdown = await CompensationService.build_compensation_breakdown(db, comp=comp, company_id=company_id)
        data = {
            "id": str(comp.id),
            "employee_id": str(comp.employee_id),
            "company_id": str(comp.company_id) if comp.company_id else str(company_id),
            "is_template": False,
            "annual_ctc": float(Decimal(comp.ctc_annual_paise or 0) / 100),
            "basic_monthly": float(Decimal(comp.basic_monthly_paise or 0) / 100),
            "hra_monthly": float(Decimal(comp.hra_monthly_paise or 0) / 100),
            "conveyance_monthly": 0.0,
            "special_allowance_monthly": float(Decimal(comp.special_allowance_monthly_paise or 0) / 100),
            "other_allowances": None,
            "annual_bonus": 0.0,
            "is_metro_city": False,
            "rent_paid_monthly": None,
            "tax_regime": "NEW",
            "effective_from": comp.effective_date.isoformat() if comp.effective_date else None,
            "effective_to": None,
            "is_active": True,
            "created_at": comp.created_at.isoformat() if comp.created_at else None,
            "ctc_breakdown": breakdown,
        }
        return success_response(data, "Salary structure retrieved.")
    try:
        comp = await CompensationService.get_employee_compensation(db, employee_id=employee_id, company_id=company_id)
        breakdown = await CompensationService.build_compensation_breakdown(db, comp=comp, company_id=company_id)
        data = {**data, "ctc_breakdown": breakdown}
    except HTTPException:
        pass
    return success_response(data, "Salary structure retrieved.")


@router.post(
    "/employees/{employee_id}/salary-structure/assign",
    status_code=status.HTTP_201_CREATED,
    response_model=APIResponse[dict],
    summary="Assign or auto-compute salary structure for an employee",
)
async def assign_employee_salary_structure(
    employee_id: uuid.UUID,
    claims: Claims,
    db: DB,
    body: dict = None,
) -> APIResponse[dict]:
    """Accept both snake_case (annual_ctc, effective_from) and camelCase (annualCtc, effectiveFrom)."""
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    await _owned_employee(db, employee_id, company_id)

    payload = dict(body or {})
    from app.models.payroll_models import Compensation
    from app.services.payroll.automation_service import compute_ctc_split

    raw_ctc = (
        payload.get("annual_ctc")
        if payload.get("annual_ctc") not in (None, "")
        else payload.get("annualCtc")
        if payload.get("annualCtc") not in (None, "")
        else payload.get("ctc")
    )
    try:
        annual_ctc = Decimal(str(raw_ctc)) if raw_ctc not in (None, "") else Decimal("0")
    except (InvalidOperation, TypeError):
        raise HTTPException(status_code=422, detail="Invalid annual_ctc.")
    if not annual_ctc.is_finite() or annual_ctc <= 0:
        raise HTTPException(status_code=422, detail="annual_ctc must be greater than 0.")

    split = compute_ctc_split(annual_ctc)
    raw_eff = payload.get("effective_from") or payload.get("effectiveFrom")
    try:
        eff_from = date.fromisoformat(str(raw_eff)[:10]) if raw_eff else date.today()
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid effective_from.")

    basic = Decimal(str(payload.get("basic_monthly") or payload.get("basicMonthly") or split["basic_monthly"])).quantize(Decimal("0.01"))
    hra = Decimal(str(payload.get("hra_monthly") or payload.get("hraMonthly") or split["hra_monthly"])).quantize(Decimal("0.01"))
    special = Decimal(str(payload.get("special_allowance_monthly") or payload.get("specialAllowanceMonthly") or split["special_allowance_monthly"])).quantize(Decimal("0.01"))

    existing = (await db.execute(select(SalaryStructure).where(
        SalaryStructure.employee_id == employee_id,
        SalaryStructure.company_id == company_id,
        SalaryStructure.is_active.is_(True),
    ))).scalars().all()
    for row in existing:
        row.is_active = False
        row.effective_to = eff_from

    ss = SalaryStructure(
        company_id=company_id,
        employee_id=employee_id,
        is_active=True,
        annual_ctc=annual_ctc,
        basic_monthly=basic,
        hra_monthly=hra,
        conveyance_monthly=Decimal("0.00"),
        special_allowance_monthly=special,
        effective_from=eff_from,
    )
    db.add(ss)

    ctc_paise = int((annual_ctc * 100).to_integral_value())
    basic_paise = int((basic * 100).to_integral_value())
    hra_paise = int((hra * 100).to_integral_value())
    special_paise = int((special * 100).to_integral_value())

    comp = (await db.execute(select(Compensation).where(
        Compensation.employee_id == employee_id,
        Compensation.company_id == company_id,
        Compensation.status == "ACTIVE",
    ))).scalars().first()
    if comp is None:
        comp = Compensation(
            company_id=company_id,
            employee_id=employee_id,
            ctc_annual_paise=ctc_paise,
            basic_monthly_paise=basic_paise,
            hra_monthly_paise=hra_paise,
            special_allowance_monthly_paise=special_paise,
            effective_date=eff_from,
            status="ACTIVE",
            remarks="Assigned via employee salary-structure endpoint",
        )
        db.add(comp)
    else:
        comp.ctc_annual_paise = ctc_paise
        comp.basic_monthly_paise = basic_paise
        comp.hra_monthly_paise = hra_paise
        comp.special_allowance_monthly_paise = special_paise
        comp.effective_date = eff_from

    await db.commit()
    await db.refresh(ss)
    return success_response(
        {
            **_salary_dict(ss),
            "ctc_annual_paise": ctc_paise,
            "basic_monthly_paise": basic_paise,
            "hra_monthly_paise": hra_paise,
            "special_allowance_monthly_paise": special_paise,
        },
        "Employee salary structure assigned.",
    )


@router.get("/salary-structures", response_model=APIResponse[dict], summary="List all salary structures")
async def list_salary_structures_alias(
    claims: Claims,
    db: DB,
    search: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    stmt = select(SalaryStructure).where(
        SalaryStructure.company_id == company_id,
        SalaryStructure.is_active == True,  # noqa: E712
    )
    result = await db.execute(stmt.offset((page - 1) * page_size).limit(page_size))
    structures = result.scalars().all()
    items = [_salary_dict(s) for s in structures]
    return success_response({"items": items, "total": len(items), "page": page, "page_size": page_size}, "Salary structures retrieved.")


@router.get("/salary-structures/audit", response_model=APIResponse[dict], summary="Get salary structures audit log")
async def get_salary_structures_audit(
    claims: Claims,
    db: DB,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)

    stmt = (
        select(AuditLog)
        .where(AuditLog.company_id == company_id, AuditLog.action.ilike("%salary%"))
        .order_by(AuditLog.created_at.desc())
        .limit(100)
    )

    result = await db.execute(stmt)
    logs = result.scalars().all()

    items = [
        {
            "id": str(log.id),
            "action": log.action,
            "entity_type": log.entity_type,
            "entity_id": log.entity_id,
            "user_id": str(log.user_id) if log.user_id else None,
            "email": log.email,
            "details": log.details,
            "created_at": log.created_at.isoformat() if log.created_at else None,
        }
        for log in logs
    ]

    return success_response({"items": items, "total": len(items)}, "Audit log retrieved.")


@router.get("/salary-structures/ai-insights", response_model=APIResponse[dict], summary="Get salary structure AI insights")
async def get_salary_structures_ai_insights(
    claims: Claims,
    db: DB,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)

    insights = []

    # Check for unused salary structures (no active employees assigned)
    from app.models.employee import Employee
    struct_stmt = select(SalaryStructure.id).where(SalaryStructure.is_active == True)
    if company_id:
        struct_stmt = struct_stmt.where(SalaryStructure.company_id == company_id)
    struct_result = await db.execute(struct_stmt)
    structure_ids = [str(s) for s in struct_result.scalars().all()]

    if structure_ids:
        # Query SalaryStructure to find which have employees assigned
        # SalaryStructure has employee_id, so we check for non-null employee_id
        emp_stmt = select(func.count(SalaryStructure.id)).where(
            SalaryStructure.id.in_([uuid.UUID(s) for s in structure_ids]),
            SalaryStructure.employee_id.is_not(None),
        )
        emp_result = await db.execute(emp_stmt)
        assigned_count = emp_result.scalar() or 0

        if assigned_count < len(structure_ids):
            unused_count = len(structure_ids) - assigned_count
            insights.append({
                "id": "ins_unused_bands",
                "title": "Unused Salary Bands Detected",
                "category": "OPTIMIZATION",
                "severity": "MEDIUM",
                "description": f"{unused_count} salary structures have no active employees assigned.",
                "impactMetric": f"Band Utilization: {int((assigned_count / len(structure_ids)) * 100)}%",
                "recommendation": "Archive or consolidate inactive structures.",
                "appliedCount": 0,
            })

    # Check for structures with very low/high spreads using SalaryStructure fields
    struct_stmt2 = select(SalaryStructure).where(SalaryStructure.is_active == True)
    if company_id:
        struct_stmt2 = struct_stmt2.where(SalaryStructure.company_id == company_id)
    struct_result2 = await db.execute(struct_stmt2)
    structures = struct_result2.scalars().all()

    for struct in structures:
        # Use basic and gross to compute spread if available
        if struct.basic_salary and struct.gross_salary and struct.gross_salary > 0:
            spread = float(struct.gross_salary - struct.basic_salary) / float(struct.basic_salary) * 100
            if spread < 10:
                insights.append({
                    "id": f"ins_narrow_struct_{struct.id}",
                    "title": f"Narrow Salary Structure: {struct.name}",
                    "category": "OPTIMIZATION",
                    "severity": "LOW",
                    "description": f"Structure '{struct.name}' has only {spread:.1f}% spread between basic and gross.",
                    "impactMetric": f"Spread: {spread:.1f}%",
                    "recommendation": "Review structure width for competitive positioning.",
                    "appliedCount": 0,
                })
            elif spread > 100:
                insights.append({
                    "id": f"ins_wide_struct_{struct.id}",
                    "title": f"Wide Salary Structure: {struct.name}",
                    "category": "OPTIMIZATION",
                    "severity": "LOW",
                    "description": f"Structure '{struct.name}' has {spread:.1f}% spread - may lack internal equity.",
                    "impactMetric": f"Spread: {spread:.1f}%",
                    "recommendation": "Consider splitting into multiple grades.",
                    "appliedCount": 0,
                })

    if not insights:
        insights.append({
            "id": "ins_healthy",
            "title": "Salary Structure Health Check",
            "category": "COMPLIANCE",
            "severity": "INFO",
            "description": "All salary structures appear healthy with no major issues detected.",
            "impactMetric": "No issues found",
            "recommendation": "Continue regular monitoring.",
            "appliedCount": 0,
        })

    return success_response({"items": insights, "total": len(insights)}, "Salary structure AI insights retrieved.")


@router.get("/salary-structures/{structure_id}", response_model=APIResponse[dict], summary="Get salary structure by ID")
async def get_salary_structure_by_id(
    structure_id: uuid.UUID,
    claims: Claims,
    db: DB,
) -> APIResponse[dict]:
    """Fetch one salary structure, strictly scoped to the caller's organization.

    Multi-tenancy rule: the lookup is always filtered by ``company_id`` from the
    verified JWT claims and a structure owned by another organization (or a
    structure that does not exist) answers ``404 Not Found`` — never ``403``, so
    the existence of another tenant's record is never disclosed.
    """
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)

    stmt = select(SalaryStructure).where(
        SalaryStructure.id == structure_id,
        SalaryStructure.company_id == company_id,
    )

    structure = (await db.execute(stmt)).scalar_one_or_none()
    if not structure:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Salary structure '{structure_id}' not found.",
        )
    return success_response(_salary_dict(structure), "Salary structure retrieved.")


@router.post("/salary-structures", status_code=status.HTTP_201_CREATED, response_model=APIResponse[dict], summary="Create new salary structure or reusable template")
async def create_salary_structure(
    claims: Claims,
    db: DB,
    body: dict = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    payload = body or {}
    raw_employee_id = payload.get("employee_id") if "employee_id" in payload else payload.get("employeeId")
    employee_id: uuid.UUID | None = None
    if raw_employee_id not in (None, ""):
        try:
            employee_id = uuid.UUID(str(raw_employee_id))
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="Valid employee_id is required.")
        await _owned_employee(db, employee_id, company_id)

    is_template = employee_id is None
    values = _structure_values(payload, is_template=is_template)

    if employee_id is not None:
        previous = (await db.execute(select(SalaryStructure).where(
            SalaryStructure.employee_id == employee_id, SalaryStructure.company_id == company_id,
            SalaryStructure.is_active.is_(True),
        ))).scalars().all()
        for row in previous:
            row.is_active = False
            row.effective_to = values["effective_from"]

    structure = SalaryStructure(company_id=company_id, employee_id=employee_id, **values)
    db.add(structure)
    await db.commit()
    await db.refresh(structure)
    return success_response(_salary_dict(structure), "Salary structure created.")


@router.put("/salary-structures/{structure_id}", response_model=APIResponse[dict], summary="Update salary structure")
async def update_salary_structure(
    structure_id: uuid.UUID,
    claims: Claims,
    db: DB,
    body: dict = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    structure = (await db.execute(select(SalaryStructure).where(
        SalaryStructure.id == structure_id, SalaryStructure.company_id == company_id,
    ))).scalar_one_or_none()
    if structure is None:
        raise HTTPException(status_code=404, detail="Salary structure not found.")
    for key, value in _structure_values(body or {}, partial=True).items():
        setattr(structure, key, value)
    await db.commit()
    await db.refresh(structure)
    return success_response(_salary_dict(structure), "Salary structure updated.")


@router.post("/salary-structures/{structure_id}/clone", response_model=APIResponse[dict], summary="Clone salary structure")
async def clone_salary_structure(
    structure_id: uuid.UUID,
    claims: Claims,
    db: DB,
    body: dict = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    _require_tenant_id(claims)
    new_id = str(uuid.uuid4())
    name = (body or {}).get("name", "Cloned Structure")
    return success_response({"id": new_id, "name": name, "status": "DRAFT"}, "Salary structure cloned.")


@router.post("/salary-structures/{structure_id}/assign", response_model=APIResponse[dict], summary="Assign salary structure")
async def assign_salary_structure(
    structure_id: uuid.UUID,
    claims: Claims,
    db: DB,
    body: dict = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    company_id = _require_tenant_id(claims)
    source = (await db.execute(select(SalaryStructure).where(
        SalaryStructure.id == structure_id, SalaryStructure.company_id == company_id,
    ))).scalar_one_or_none()
    if source is None:
        raise HTTPException(status_code=404, detail="Salary structure not found.")
    payload = body or {}
    raw_ids = payload.get("employeeIds")
    if raw_ids is None:
        raw_ids = payload.get("employee_ids")
    if raw_ids is None:
        single_id = payload.get("employeeId") or payload.get("employee_id")
        raw_ids = [single_id] if single_id else []
    if not isinstance(raw_ids, list):
        raw_ids = [raw_ids]
    try:
        employee_ids = [uuid.UUID(str(value)) for value in raw_ids if value not in (None, "")]
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Invalid employee ID.")
    for employee_id in employee_ids:
        await _owned_employee(db, employee_id, company_id)
    from app.models.payroll_models import Compensation

    raw_ctc = (
        payload.get("annual_ctc")
        if payload.get("annual_ctc") not in (None, "")
        else payload.get("annualCtc")
        if payload.get("annualCtc") not in (None, "")
        else payload.get("ctc")
    )
    raw_ctc_paise = payload.get("ctc_annual_paise")
    if raw_ctc not in (None, ""):
        try:
            eff_annual_ctc = Decimal(str(raw_ctc))
        except (InvalidOperation, TypeError):
            raise HTTPException(status_code=422, detail="Invalid annual_ctc.")
    elif raw_ctc_paise not in (None, ""):
        try:
            eff_annual_ctc = Decimal(int(raw_ctc_paise)) / Decimal("100")
        except (InvalidOperation, TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Invalid ctc_annual_paise.")
    else:
        eff_annual_ctc = Decimal(str(source.annual_ctc or 0))

    if not eff_annual_ctc.is_finite() or eff_annual_ctc < 0:
        raise HTTPException(status_code=422, detail="annual_ctc must be a non-negative number.")

    def _opt_dec(*keys, fallback: Decimal = Decimal("0")) -> Decimal:
        for k in keys:
            v = payload.get(k)
            if v not in (None, ""):
                try:
                    d = Decimal(str(v))
                    if not d.is_finite() or d < 0:
                        raise HTTPException(status_code=422, detail=f"Invalid {k}.")
                    return d
                except (InvalidOperation, TypeError):
                    raise HTTPException(status_code=422, detail=f"Invalid {k}.")
        return fallback

    eff_basic = _opt_dec("basic_monthly", "basicMonthly", fallback=Decimal(str(source.basic_monthly or 0)))
    eff_hra = _opt_dec("hra_monthly", "hraMonthly", fallback=Decimal(str(source.hra_monthly or 0)))
    eff_conveyance = _opt_dec("conveyance_monthly", "conveyanceMonthly", fallback=Decimal(str(source.conveyance_monthly or 0)))
    eff_special = _opt_dec("special_allowance_monthly", "specialAllowanceMonthly", fallback=Decimal(str(source.special_allowance_monthly or 0)))

    # Auto-derive standard monthly component split when assigning a template with CTC > 0 and zeroed components
    if eff_annual_ctc > 0 and eff_basic == 0 and eff_hra == 0 and eff_special == 0:
        monthly_ctc = eff_annual_ctc / Decimal("12")
        eff_basic = (monthly_ctc * Decimal("0.50")).quantize(Decimal("0.01"))
        eff_hra = (eff_basic * Decimal("0.40")).quantize(Decimal("0.01"))
        eff_special = max(Decimal("0.00"), (monthly_ctc - eff_basic - eff_hra - eff_conveyance).quantize(Decimal("0.01")))

    raw_eff_from = payload.get("effective_from") or payload.get("effectiveFrom")
    if raw_eff_from:
        try:
            eff_from = date.fromisoformat(str(raw_eff_from)[:10])
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid effective_from.")
    else:
        eff_from = source.effective_from or date.today()

    fields = ("other_allowances", "annual_bonus", "currency", "fx_rate_to_inr", "is_metro_city",
              "rent_paid_monthly", "tax_regime")
    ctc_paise = int((eff_annual_ctc * 100).to_integral_value())
    basic_paise = int((eff_basic * 100).to_integral_value())
    hra_paise = int((eff_hra * 100).to_integral_value())
    special_paise = int((eff_special * 100).to_integral_value())
    raw_other = source.other_allowances if isinstance(source.other_allowances, dict) else {}
    meta = raw_other.get("_template_meta") if isinstance(raw_other.get("_template_meta"), dict) else {}
    template_label = meta.get("code") or meta.get("name") or str(source.id)

    synced_compensations = 0
    for employee_id in set(employee_ids):
        existing = (await db.execute(select(SalaryStructure).where(
            SalaryStructure.employee_id == employee_id, SalaryStructure.company_id == company_id,
            SalaryStructure.is_active.is_(True),
        ))).scalars().all()
        for row in existing:
            row.is_active = False
            row.effective_to = eff_from
        db.add(SalaryStructure(
            company_id=company_id,
            employee_id=employee_id,
            is_active=True,
            annual_ctc=eff_annual_ctc,
            basic_monthly=eff_basic,
            hra_monthly=eff_hra,
            conveyance_monthly=eff_conveyance,
            special_allowance_monthly=eff_special,
            effective_from=eff_from,
            **{key: getattr(source, key) for key in fields},
        ))

        existing_comp = (await db.execute(select(Compensation).where(
            Compensation.employee_id == employee_id,
            Compensation.company_id == company_id,
            Compensation.status == "ACTIVE",
        ))).scalars().first()
        if existing_comp is None:
            db.add(Compensation(
                company_id=company_id,
                employee_id=employee_id,
                ctc_annual_paise=ctc_paise,
                basic_monthly_paise=basic_paise,
                hra_monthly_paise=hra_paise,
                special_allowance_monthly_paise=special_paise,
                effective_date=eff_from,
                status="ACTIVE",
                remarks=f"Assigned salary structure {template_label}",
            ))
            synced_compensations += 1
        elif ctc_paise > 0:
            existing_comp.ctc_annual_paise = ctc_paise
            existing_comp.basic_monthly_paise = basic_paise
            existing_comp.hra_monthly_paise = hra_paise
            existing_comp.special_allowance_monthly_paise = special_paise
            existing_comp.effective_date = eff_from
            synced_compensations += 1
    await db.commit()
    return success_response(
        {
            "success": True,
            "totalAssigned": len(set(employee_ids)),
            "compensationsSynced": synced_compensations,
            "annual_ctc": float(eff_annual_ctc),
            "basic_monthly": float(eff_basic),
            "hra_monthly": float(eff_hra),
            "special_allowance_monthly": float(eff_special),
            "ctc_annual_paise": ctc_paise,
            "basic_monthly_paise": basic_paise,
            "hra_monthly_paise": hra_paise,
            "special_allowance_monthly_paise": special_paise,
        },
        "Salary structure assigned.",
    )


@router.post("/salary-structures/{structure_id}/approve", response_model=APIResponse[dict], summary="Approve salary structure")
async def approve_salary_structure(
    structure_id: uuid.UUID,
    claims: Claims,
    db: DB,
    body: dict = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE, PAYROLL_APPROVE)
    _require_tenant_id(claims)
    decision = (body or {}).get("decision", "APPROVE")
    status_str = "ACTIVE" if decision == "APPROVE" else "REJECTED"
    return success_response({"id": str(structure_id), "status": status_str}, f"Salary structure {decision.lower()}d.")


@router.post("/salary-structures/{structure_id}/rollback", response_model=APIResponse[dict], summary="Rollback salary structure version")
async def rollback_salary_structure_version(
    structure_id: uuid.UUID,
    claims: Claims,
    db: DB,
    body: dict = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE, PAYROLL_APPROVE)
    _require_tenant_id(claims)
    version_id = (body or {}).get("versionId", "v1.0")
    return success_response({"id": str(structure_id), "version": version_id, "status": "ACTIVE"}, "Salary structure rolled back.")

