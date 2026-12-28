"""Compensation router for Payroll v2."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Optional
from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.dependencies import Claims
from app.api.payroll.permissions import (
    PAYROLL_APPROVE,
    PAYROLL_READ,
    PAYROLL_SALARY_MANAGE,
    _require_payroll_permission,
    _require_tenant_id,
    _role,
    _uid,
)
from app.db.database import get_db_session
from app.schemas.payroll_v2.compensation import (
    CompensationBulkImportApplyRequest,
    CompensationRevisionApproveRequest,
    CompensationRevisionRejectRequest,
)
from app.services.payroll.compensation_service import CompensationService

router = APIRouter(tags=["Payroll v2 - Compensation"])


def _ok(data: Any, message: str = "Operation successful") -> dict[str, Any]:
    return {"success": True, "data": data, "message": message}


# GET /api/v2/payroll/compensations
@router.get("/compensations", summary="List employee compensations")
async def list_compensations(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    department: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    from sqlalchemy import func, select
    from app.models.employee import Employee
    from app.models.payroll import SalaryStructure

    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    res = await CompensationService.list_compensations(
        session=db,
        company_id=c_uuid,
        page=page,
        limit=limit,
        department=department,
        search=search,
    )
    raw_items = list(res.get("items") or [])
    emp_ids = [c.employee_id for c in raw_items if getattr(c, "employee_id", None) is not None]

    struct_by_emp: dict[uuid.UUID, SalaryStructure] = {}
    if emp_ids:
        try:
            ss_rows = (
                await db.execute(
                    select(SalaryStructure)
                    .where(
                        SalaryStructure.company_id == c_uuid,
                        SalaryStructure.employee_id.in_(emp_ids),
                        SalaryStructure.is_active.is_(True),
                    )
                    .order_by(SalaryStructure.effective_from.desc(), SalaryStructure.created_at.desc())
                )
            ).scalars().all()
            for ss in ss_rows:
                if ss.employee_id is not None and ss.employee_id not in struct_by_emp:
                    struct_by_emp[ss.employee_id] = ss
        except Exception:
            pass

    enriched_items: list[dict[str, Any]] = []
    with_structure_count = 0
    for c in raw_items:
        d = _comp_detail(c)
        ss = struct_by_emp.get(c.employee_id)
        ss_meta = {}
        if ss is not None and isinstance(getattr(ss, "other_allowances", None), dict):
            raw_m = ss.other_allowances.get("_template_meta")
            if isinstance(raw_m, dict):
                ss_meta = raw_m
        has_struct = bool(
            (ss is not None and float(ss.annual_ctc or 0) > 0)
            or int(getattr(c, "ctc_annual_paise", 0) or 0) > 0
        )
        if has_struct:
            with_structure_count += 1
        d["salary_structure_id"] = str(ss.id) if ss is not None else None
        d["salary_structure_name"] = ss_meta.get("name") or ss_meta.get("code") or None
        d["has_structure"] = has_struct
        enriched_items.append(d)

    total_active_emps = 0
    try:
        total_active_emps = int(
            (
                await db.execute(
                    select(func.count(Employee.id)).where(
                        Employee.company_id == c_uuid,
                        Employee.is_deleted == False,  # noqa: E712
                        Employee.is_active == True,  # noqa: E712
                        Employee.status == "ACTIVE",
                    )
                )
            ).scalar()
            or 0
        )
    except Exception:
        total_active_emps = len(enriched_items)

    without_structure = max(0, total_active_emps - with_structure_count)
    return _ok(
        {
            "items": enriched_items,
            "total": int(res.get("total") or 0),
            "page": int(res.get("page") or page),
            "limit": int(res.get("limit") or limit),
            "summary": {
                "total_active_employees": total_active_emps,
                "with_structure": with_structure_count,
                "without_structure": without_structure,
            },
        },
        "Compensations retrieved successfully",
    )


def _comp_detail(c) -> dict[str, Any]:
    currency = c.__dict__.get("currency", "INR")
    fx_rate = Decimal(str(c.__dict__.get("fx_rate_to_inr", Decimal("1"))))
    from app.services.payroll.global_payroll import convert_minor_units
    return {
        "id": str(c.id),
        "employee_id": str(c.employee_id),
        "company_id": str(c.company_id) if c.company_id else None,
        "ctc_annual_paise": c.ctc_annual_paise,
        "ctc_annual_inr": float(Decimal(c.ctc_annual_paise) / 100 * fx_rate),
        "ctc_annual_inr_paise": convert_minor_units(c.ctc_annual_paise, fx_rate),
        "basic_monthly_paise": c.basic_monthly_paise,
        "basic_monthly_inr": float(Decimal(c.basic_monthly_paise) / 100 * fx_rate),
        "basic_monthly_inr_paise": convert_minor_units(c.basic_monthly_paise, fx_rate),
        "hra_monthly_paise": c.hra_monthly_paise,
        "hra_monthly_inr": float(Decimal(c.hra_monthly_paise) / 100 * fx_rate),
        "hra_monthly_inr_paise": convert_minor_units(c.hra_monthly_paise, fx_rate),
        "special_allowance_monthly_paise": c.special_allowance_monthly_paise,
        "special_allowance_monthly_inr": float(Decimal(c.special_allowance_monthly_paise) / 100 * fx_rate),
        "special_allowance_monthly_inr_paise": convert_minor_units(c.special_allowance_monthly_paise, fx_rate),
        "currency": currency,
        "fx_rate_to_inr": str(fx_rate),
        "ctc_annual_major": c.ctc_annual_paise / 100.0,
        "basic_monthly_major": c.basic_monthly_paise / 100.0,
        "hra_monthly_major": c.hra_monthly_paise / 100.0,
        "special_allowance_monthly_major": c.special_allowance_monthly_paise / 100.0,
        "effective_date": str(c.effective_date),
        "status": c.status,
        "remarks": c.remarks,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


# GET /api/v2/payroll/compensations/export (registered BEFORE /compensations/{employeeId})
@router.get("/compensations/export", summary="Export active employee compensations as CSV")
async def export_compensations_csv(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    res = await CompensationService.list_compensations(session=db, company_id=c_uuid, page=1, limit=5000)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "employee_id", "ctc_calculation_mode", "annual_ctc_paise", "annual_gross_paise",
        "monthly_gross_paise", "basic_monthly_paise", "hra_monthly_paise",
        "special_allowance_monthly_paise", "employer_cost_annual_paise",
        "discrepancy_detected", "effective_date", "status",
    ])
    for c in res["items"]:
        bd = await CompensationService.build_compensation_breakdown(db, comp=c, company_id=c_uuid)
        writer.writerow([
            bd["employee_id"], bd["ctc_calculation_mode"], bd["annual_ctc_paise"],
            bd["annual_gross_paise"], bd["monthly_gross_paise"], bd["basic_monthly_paise"],
            bd["hra_monthly_paise"], bd["special_allowance_monthly_paise"],
            bd["employer_cost_annual_paise"], bd["discrepancy_detected"],
            bd["effective_date"], bd["status"],
        ])
    return Response(
        content=buf.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="compensations_export.csv"'},
    )


# GET /api/v2/payroll/compensations/{employeeId}
@router.get("/compensations/{employeeId}", summary="Get active compensation for an employee")
async def get_employee_compensation(
    employeeId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    comp = await CompensationService.get_employee_compensation(db, employee_id=employeeId, company_id=c_uuid)
    breakdown = await CompensationService.build_compensation_breakdown(db, comp=comp, company_id=c_uuid)
    return _ok(breakdown, "Employee compensation retrieved successfully")


@router.get("/compensations/{employeeId}/history", summary="Get compensation history for an employee")
async def get_employee_compensation_history(
    employeeId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    history = await CompensationService.get_compensation_history(db, employee_id=employeeId, company_id=c_uuid)
    items = [await CompensationService.build_compensation_breakdown(db, comp=c, company_id=c_uuid) for c in history]
    return _ok({"items": items, "total": len(items)}, "Compensation history retrieved successfully")


class AssignCompensationRequest(BaseModel):
    ctc_annual_paise: int
    basic_monthly_paise: Optional[int] = None
    hra_monthly_paise: Optional[int] = None
    special_allowance_monthly_paise: Optional[int] = None
    effective_date: Optional[date] = None
    remarks: Optional[str] = None
    currency: Optional[str] = None
    fx_rate_to_inr: Optional[Decimal] = None
    ctc_calculation_mode: Optional[str] = Field(default=None, description="LEGACY_GROSS_EQUIVALENT or CTC_INCLUSIVE")


# PUT /api/v2/payroll/compensations/{employeeId}
@router.put("/compensations/{employeeId}", summary="Assign or update employee CTC structure")
async def update_employee_compensation(
    employeeId: uuid.UUID,
    payload: AssignCompensationRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    comp = await CompensationService.assign_or_update_compensation(
        session=db,
        employee_id=employeeId,
        company_id=c_uuid,
        ctc_annual_paise=payload.ctc_annual_paise,
        basic_monthly_paise=payload.basic_monthly_paise,
        hra_monthly_paise=payload.hra_monthly_paise,
        special_allowance_monthly_paise=payload.special_allowance_monthly_paise,
        effective_date=payload.effective_date,
        remarks=payload.remarks,
        currency=payload.currency,
        fx_rate_to_inr=payload.fx_rate_to_inr,
        ctc_calculation_mode=payload.ctc_calculation_mode,
    )
    breakdown = await CompensationService.build_compensation_breakdown(db, comp=comp, company_id=c_uuid)
    return _ok(breakdown, "Employee compensation updated successfully")


class CtcReconciliationProposalCreateRequest(BaseModel):
    employee_id: uuid.UUID
    strategy: str = Field(..., description="RECLASSIFY_CTC_TO_TOTAL_COST | REBALANCE_GROSS_TO_FIT_CTC")
    reason: str = Field(..., min_length=3, max_length=500)
    effective_date: Optional[date] = None


def _proposal_dict(p) -> dict[str, Any]:
    return {
        "id": str(p.id),
        "company_id": str(p.company_id),
        "employee_id": str(p.employee_id),
        "compensation_id": str(p.compensation_id) if p.compensation_id else None,
        "current_stored_ctc_paise": int(p.current_stored_ctc_paise),
        "current_monthly_gross_paise": int(p.current_monthly_gross_paise),
        "current_employer_cost_annual_paise": int(p.current_employer_cost_annual_paise),
        "projected_total_cost_annual_paise": int(p.projected_total_cost_annual_paise),
        "proposed_ctc_annual_paise": int(p.proposed_ctc_annual_paise),
        "proposed_monthly_gross_paise": int(p.proposed_monthly_gross_paise),
        "proposed_mode": p.proposed_mode,
        "strategy": p.strategy,
        "effective_date": str(p.effective_date),
        "status": p.status,
        "reason": p.reason,
        "applied_compensation_id": str(p.applied_compensation_id) if p.applied_compensation_id else None,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


@router.get("/compensation/reconciliation/preview", summary="Preview legacy CTC vs employer cost discrepancies")
async def preview_ctc_reconciliation(
    employeeId: Optional[uuid.UUID] = Query(None),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    res = await CompensationService.preview_ctc_reconciliation(
        db, company_id=c_uuid, employee_id=employeeId
    )
    return _ok(res, "CTC reconciliation preview generated successfully")


@router.get("/compensation/reconciliation/proposals", summary="List CTC reconciliation proposals")
async def list_ctc_reconciliation_proposals(
    status: Optional[str] = Query(None),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE, PAYROLL_APPROVE)
    c_uuid = _require_tenant_id(claims)
    items = await CompensationService.list_reconciliation_proposals(db, company_id=c_uuid, status_filter=status)
    return _ok([_proposal_dict(p) for p in items], "CTC reconciliation proposals retrieved successfully")


@router.post("/compensation/reconciliation/proposals", status_code=status.HTTP_201_CREATED, summary="Create an approval-gated CTC reconciliation proposal")
async def create_ctc_reconciliation_proposal(
    payload: CtcReconciliationProposalCreateRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    prop = await CompensationService.create_reconciliation_proposal(
        db,
        company_id=c_uuid,
        employee_id=payload.employee_id,
        strategy=payload.strategy,
        reason=payload.reason,
        effective_date=payload.effective_date,
        actor_id=_uid(claims),
        actor_role=_role(claims),
    )
    return _ok(_proposal_dict(prop), "CTC reconciliation proposal created successfully")


@router.post("/compensation/reconciliation/proposals/{proposalId}/approve", summary="Approve and apply CTC reconciliation proposal (maker-checker)")
async def approve_ctc_reconciliation_proposal(
    proposalId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_APPROVE)
    c_uuid = _require_tenant_id(claims)
    prop = await CompensationService.approve_reconciliation_proposal(
        db,
        proposal_id=proposalId,
        company_id=c_uuid,
        actor_id=_uid(claims),
        actor_role=_role(claims),
    )
    return _ok(_proposal_dict(prop), "CTC reconciliation proposal approved and applied successfully")


@router.post("/compensation/reconciliation/proposals/{proposalId}/reject", summary="Reject CTC reconciliation proposal")
async def reject_ctc_reconciliation_proposal(
    proposalId: uuid.UUID,
    payload: CompensationRevisionRejectRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_APPROVE)
    c_uuid = _require_tenant_id(claims)
    prop = await CompensationService.reject_reconciliation_proposal(
        db,
        proposal_id=proposalId,
        company_id=c_uuid,
        reason=payload.reason,
        actor_id=_uid(claims),
        actor_role=_role(claims),
    )
    return _ok(_proposal_dict(prop), "CTC reconciliation proposal rejected successfully")


# POST /api/v2/payroll/compensation/bulk-import/preview
@router.post("/compensation/bulk-import/preview", summary="Preview bulk compensation import file")
async def preview_compensation_bulk_import(
    file: UploadFile = File(..., description="CSV or XLSX file for compensation import"),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    res = await CompensationService.preview_bulk_import(session=db, file=file, company_id=c_uuid)
    return _ok(res, "Bulk import preview generated successfully")


# POST /api/v2/payroll/compensation/bulk-import/apply
@router.post("/compensation/bulk-import/apply", summary="Apply bulk compensation import from preview token")
async def apply_compensation_bulk_import(
    payload: CompensationBulkImportApplyRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    user_id = _uid(claims)
    user_role = _role(claims)
    c_uuid = _require_tenant_id(claims)
    res = await CompensationService.apply_bulk_import(
        session=db,
        preview_token=payload.preview_token,
        company_id=c_uuid,
        user_id=user_id,
        user_role=user_role,
    )
    return _ok(res, "Bulk compensation import applied successfully")


# POST /api/v2/payroll/compensation/revisions/{revisionId}/approve
@router.post("/compensation/revisions/{revisionId}/approve", summary="Approve compensation revision")
async def approve_compensation_revision(
    revisionId: uuid.UUID,
    payload: Optional[CompensationRevisionApproveRequest] = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE, PAYROLL_APPROVE)
    user_id = _uid(claims)
    user_role = _role(claims)
    remarks = payload.remarks if payload else None
    rev = await CompensationService.approve_compensation_revision(
        session=db,
        revision_id=revisionId,
        company_id=_require_tenant_id(claims),
        user_id=user_id,
        user_role=user_role,
        remarks=remarks,
    )
    return _ok({
        "id": str(rev.id),
        "employee_id": str(rev.employee_id),
        "status": rev.status,
        "new_ctc_annual_paise": rev.new_ctc_annual_paise,
        "effective_date": str(rev.effective_date),
        "approved_at": rev.approved_at.isoformat() if rev.approved_at else None,
        "remarks": rev.remarks,
    }, "Compensation revision approved successfully")


# POST /api/v2/payroll/compensation/revisions/{revisionId}/reject
@router.post("/compensation/revisions/{revisionId}/reject", summary="Reject compensation revision")
async def reject_compensation_revision(
    revisionId: uuid.UUID,
    payload: CompensationRevisionRejectRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE, PAYROLL_APPROVE)
    user_id = _uid(claims)
    user_role = _role(claims)
    rev = await CompensationService.reject_compensation_revision(
        session=db,
        revision_id=revisionId,
        company_id=_require_tenant_id(claims),
        user_id=user_id,
        user_role=user_role,
        reason=payload.reason,
    )
    return _ok({
        "id": str(rev.id),
        "employee_id": str(rev.employee_id),
        "status": rev.status,
        "rejected_at": rev.rejected_at.isoformat() if rev.rejected_at else None,
        "rejection_reason": rev.rejection_reason,
    }, "Compensation revision rejected successfully")
