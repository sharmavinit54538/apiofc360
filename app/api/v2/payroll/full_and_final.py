"""Full & Final Settlement router for Payroll v2."""

from __future__ import annotations

import uuid
from typing import Any, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.dependencies import Claims
from app.models.employee import Employee
from app.api.payroll.permissions import (
    PAYROLL_APPROVE,
    PAYROLL_FINALIZE,
    PAYROLL_FNF_APPROVE,
    PAYROLL_FNF_MANAGE,
    PAYROLL_PAYMENT_INITIATE,
    PAYROLL_PAYMENT_RECONCILE,
    PAYROLL_READ,
    _require_payroll_permission,
    _require_tenant_id,
    _role,
    _uid,
)
from app.db.database import get_db_session
from app.schemas.payroll_v2.full_and_final import (
    FullAndFinalApproveRequest,
    FullAndFinalGratuityAuthorizeRequest,
    FullAndFinalCreateRequest,
    FullAndFinalFinalizeRequest,
    FullAndFinalPaymentConfirmRequest,
    FullAndFinalPaymentInitiateRequest,
    FullAndFinalRejectRequest,
    FullAndFinalReviewRequest,
)
from app.services.payroll.full_and_final_service import FullAndFinalService
from app.services.payroll.idempotency_service import get_optional_idempotency_key

router = APIRouter(tags=["Payroll v2 - Full and Final"])


def _ok(data: Any, message: str = "Operation successful") -> dict[str, Any]:
    return {"success": True, "data": data, "message": message}


def _fnf_dict(item) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "employee_id": str(item.employee_id),
        "company_id": str(item.company_id) if item.company_id else None,
        "resignation_date": str(item.resignation_date),
        "last_working_date": str(item.last_working_date),
        "exit_type": item.exit_type,
        "reason": item.reason,
        "notice_period_days_required": item.notice_period_days_required,
        "notice_period_days_served": item.notice_period_days_served,
        "shortfall_days": item.shortfall_days,
        "status": item.status,
        "gross_earnings_paise": int(getattr(item, "gross_earnings_paise", 0) or 0),
        "total_deductions_paise": int(getattr(item, "total_deductions_paise", 0) or 0),
        "net_payable_paise": int(item.net_payable_paise or 0),
        "paid_amount_paise": int(getattr(item, "paid_amount_paise", 0) or 0),
        "payment_status": getattr(item, "payment_status", "PENDING") or "PENDING",
        "payment_reference": getattr(item, "payment_reference", None),
        "payment_utr": getattr(item, "payment_utr", None),
        "payment_date": item.payment_date.isoformat() if getattr(item, "payment_date", None) else None,
        "settlement_breakup": getattr(item, "settlement_breakup", None),
        "remarks": item.remarks,
        "notes": item.notes,
        "statement_path": item.statement_path,
        "settled_at": item.settled_at.isoformat() if item.settled_at else None,
        "settlement_sheet_hash": item.settlement_sheet_hash,
        "generated_letters": item.generated_letters_json or [],
        "reviewed_by": str(getattr(item, "reviewed_by", None)) if getattr(item, "reviewed_by", None) else None,
        "reviewed_at": item.reviewed_at.isoformat() if getattr(item, "reviewed_at", None) else None,
        "approved_by": str(item.approved_by) if item.approved_by else None,
        "approved_at": item.approved_at.isoformat() if item.approved_at else None,
        "finalized_by": str(item.finalized_by) if item.finalized_by else None,
        "finalized_at": item.finalized_at.isoformat() if item.finalized_at else None,
        "rejected_by": str(item.rejected_by) if item.rejected_by else None,
        "rejected_at": item.rejected_at.isoformat() if item.rejected_at else None,
        "rejection_reason": item.rejection_reason,
        "created_at": item.created_at.isoformat() if item.created_at else None,
    }


@router.get("/full-and-final", summary="List full and final settlements")
async def list_full_and_final(
    status: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FNF_MANAGE, PAYROLL_FNF_APPROVE, PAYROLL_READ)
    c_uuid = _require_tenant_id(claims)
    res = await FullAndFinalService.list_settlements(
        session=db,
        company_id=c_uuid,
        status_filter=status,
        department=department,
        search=search,
        page=page,
        limit=limit,
    )
    items = [_fnf_dict(i) for i in res["items"]]
    return _ok({
        "items": items,
        "total": res["total"],
        "page": res["page"],
        "limit": res["limit"],
    }, "Full and final settlements retrieved successfully")


async def _resolve_employee_uuid(db: AsyncSession, raw_id: str, company_id: uuid.UUID) -> uuid.UUID:
    """Accept either a UUID string or an employee_code (e.g. EMP-202612-0002)."""
    clean = str(raw_id or "").strip()
    if not clean:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="employeeId is required.")
    try:
        parsed_uuid = uuid.UUID(clean)
        emp_id = await db.scalar(
            select(Employee.id).where(
                Employee.id == parsed_uuid,
                Employee.company_id == company_id,
                Employee.is_deleted.is_(False),
            )
        )
    except ValueError:
        emp_id = await db.scalar(
            select(Employee.id).where(
                Employee.employee_id == clean,
                Employee.company_id == company_id,
                Employee.is_deleted.is_(False),
            )
        )
    if emp_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Employee '{clean}' not found.")
    return emp_id


@router.post("/full-and-final", status_code=status.HTTP_201_CREATED, summary="Initiate full and final settlement")
async def create_full_and_final(
    payload: FullAndFinalCreateRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FNF_MANAGE)
    c_uuid = _require_tenant_id(claims)
    employee_uuid = await _resolve_employee_uuid(db, payload.employee_id, c_uuid)
    settlement = await FullAndFinalService.create_settlement(
        session=db,
        employee_id=employee_uuid,
        exit_details=payload.exit_details,
        remarks=payload.remarks,
        user_id=_uid(claims),
        user_role=_role(claims),
        company_id=c_uuid,
    )
    return _ok(_fnf_dict(settlement), "Full and final settlement initiated successfully")


@router.get("/full-and-final/{fnfId}", summary="Get full and final settlement details")
async def get_full_and_final(
    fnfId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FNF_MANAGE, PAYROLL_FNF_APPROVE, PAYROLL_READ)
    c_uuid = _require_tenant_id(claims)
    settlement = await FullAndFinalService.get_settlement(db, fnfId, company_id=c_uuid)
    return _ok(_fnf_dict(settlement), "Full and final settlement details retrieved successfully")


@router.post("/full-and-final/{fnfId}/calculate", summary="Calculate complete itemized FnF settlement from real records")
async def calculate_full_and_final(
    fnfId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FNF_MANAGE)
    c_uuid = _require_tenant_id(claims)
    settlement = await FullAndFinalService.calculate_settlement(
        session=db,
        fnf_id=fnfId,
        user_id=_uid(claims),
        user_role=_role(claims),
        company_id=c_uuid,
    )
    return _ok(_fnf_dict(settlement), "Full and final settlement calculated successfully")


@router.post("/full-and-final/{fnfId}/submit-for-review", summary="Submit calculated FnF settlement for review")
async def review_full_and_final(
    fnfId: uuid.UUID,
    payload: Optional[FullAndFinalReviewRequest] = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FNF_MANAGE)
    c_uuid = _require_tenant_id(claims)
    settlement = await FullAndFinalService.submit_for_review(
        session=db,
        fnf_id=fnfId,
        remarks=payload.remarks if payload else None,
        user_id=_uid(claims),
        user_role=_role(claims),
        company_id=c_uuid,
    )
    return _ok(_fnf_dict(settlement), "Full and final settlement submitted for review")


@router.post("/full-and-final/{fnfId}/authorize-gratuity", summary="Record independent gratuity entitlement approval")
async def authorize_gratuity(fnfId: uuid.UUID, payload: FullAndFinalGratuityAuthorizeRequest,
                             claims: Claims = None, db: AsyncSession = Depends(get_db_session)):
    _require_payroll_permission(claims, PAYROLL_FNF_APPROVE)
    from app.services.payroll.gratuity_authorization_service import authorize
    data = await authorize(db, company_id=_require_tenant_id(claims), settlement_id=fnfId,
                           actor_id=_uid(claims), approved_amount_paise=payload.approved_amount_paise,
                           verified_wage_paise=payload.verified_wage_paise,
                           evidence=payload.model_dump(exclude={"approved_amount_paise","verified_wage_paise"}))
    return _ok(data, "Gratuity entitlement authorized; financial settlement and payment remain separate")


@router.post("/full-and-final/{fnfId}/approve", summary="Approve full and final settlement")
async def approve_full_and_final(
    fnfId: uuid.UUID,
    payload: Optional[FullAndFinalApproveRequest] = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FNF_APPROVE, PAYROLL_APPROVE)
    c_uuid = _require_tenant_id(claims)
    settlement = await FullAndFinalService.approve_settlement(
        session=db,
        fnf_id=fnfId,
        user_id=_uid(claims),
        user_role=_role(claims),
        remarks=payload.remarks if payload else None,
        company_id=c_uuid,
    )
    return _ok(_fnf_dict(settlement), "Full and final settlement approved successfully")


@router.post("/full-and-final/{fnfId}/finalize", summary="Finalize full and final settlement")
async def finalize_full_and_final(
    fnfId: uuid.UUID,
    payload: Optional[FullAndFinalFinalizeRequest] = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FNF_APPROVE, PAYROLL_FINALIZE)
    c_uuid = _require_tenant_id(claims)
    settlement = await FullAndFinalService.finalize_settlement(
        session=db,
        fnf_id=fnfId,
        user_id=_uid(claims),
        user_role=_role(claims),
        notes=payload.notes if payload else None,
        company_id=c_uuid,
    )
    return _ok(_fnf_dict(settlement), "Full and final settlement finalized successfully")


@router.post("/full-and-final/{fnfId}/initiate-payment", summary="Initiate payment for finalized FnF settlement")
async def initiate_full_and_final_payment(
    fnfId: uuid.UUID,
    payload: Optional[FullAndFinalPaymentInitiateRequest] = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_INITIATE, PAYROLL_FNF_APPROVE)
    c_uuid = _require_tenant_id(claims)
    settlement = await FullAndFinalService.initiate_payment(
        session=db,
        fnf_id=fnfId,
        payment_reference=payload.payment_reference if payload else None,
        notes=payload.notes if payload else None,
        user_id=_uid(claims),
        user_role=_role(claims),
        company_id=c_uuid,
    )
    return _ok(_fnf_dict(settlement), "Full and final settlement payment initiated")


@router.post("/full-and-final/{fnfId}/confirm-payment", summary="Verify & reconcile bank payment for finalized FnF settlement")
async def confirm_full_and_final_payment(
    fnfId: uuid.UUID,
    payload: FullAndFinalPaymentConfirmRequest,
    claims: Claims = None,
    idempotency_key: Optional[str] = Depends(get_optional_idempotency_key),
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_RECONCILE, PAYROLL_FNF_APPROVE)
    c_uuid = _require_tenant_id(claims)
    settlement = await FullAndFinalService.confirm_payment(
        session=db,
        fnf_id=fnfId,
        payment_reference=payload.payment_reference,
        amount_paise=payload.amount_paise,
        payment_date_val=payload.payment_date,
        bank_utr=payload.bank_utr,
        evidence_notes=payload.evidence_notes,
        idempotency_key=idempotency_key,
        user_id=_uid(claims),
        user_role=_role(claims),
        company_id=c_uuid,
    )
    return _ok(_fnf_dict(settlement), "Full and final settlement payment verified and reconciled")


@router.post("/full-and-final/{fnfId}/reject", summary="Reject full and final settlement")
async def reject_full_and_final(
    fnfId: uuid.UUID,
    payload: FullAndFinalRejectRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FNF_APPROVE, PAYROLL_APPROVE)
    c_uuid = _require_tenant_id(claims)
    settlement = await FullAndFinalService.reject_settlement(
        session=db,
        fnf_id=fnfId,
        user_id=_uid(claims),
        user_role=_role(claims),
        reason=payload.reason,
        company_id=c_uuid,
    )
    return _ok(_fnf_dict(settlement), "Full and final settlement rejected")


@router.post("/full-and-final/{fnfId}/settle", summary="Settle paid FnF after 100% clearance and generate exit letters")
async def settle_full_and_final(
    fnfId: uuid.UUID, claims: Claims = None, db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FNF_MANAGE, PAYROLL_FNF_APPROVE)
    c_uuid = _require_tenant_id(claims)
    await FullAndFinalService.get_settlement(db, fnfId, company_id=c_uuid)
    from app.services.fnf_workflow_service import FnFWorkflowService
    try:
        settlement = await FnFWorkflowService(db).settle_payroll_fnf(
            fnfId, actor_id=_uid(claims), actor_role=_role(claims),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _ok(_fnf_dict(settlement), "Full and final settlement settled; PDF and exit letters generated")


@router.get("/full-and-final/{fnfId}/statement/download", summary="Download full and final settlement statement")
async def download_full_and_final_statement(
    fnfId: uuid.UUID,
    claims: Claims,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_FNF_MANAGE, PAYROLL_FNF_APPROVE, PAYROLL_READ)
    c_uuid = _require_tenant_id(claims)
    settlement = await FullAndFinalService.get_settlement(db, fnfId, company_id=c_uuid)
    if str(settlement.company_id) != str(c_uuid):
        raise HTTPException(status_code=404, detail="Full & Final settlement not found.")
    content_bytes, filename = await FullAndFinalService.generate_statement(db, fnf_id=fnfId, company_id=c_uuid)
    return Response(
        content=content_bytes,
        media_type="application/pdf" if filename.lower().endswith(".pdf") else "text/plain",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
