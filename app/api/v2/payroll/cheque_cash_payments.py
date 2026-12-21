"""Payroll v2 Router for Cheque and Cash Salary Disbursements."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Optional
from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.dependencies import Claims
from app.api.payroll.permissions import (
    PAYROLL_APPROVE,
    PAYROLL_PAYMENT_INITIATE,
    PAYROLL_PAYMENT_RECONCILE,
    PAYROLL_READ,
    _require_payroll_permission,
    _require_tenant_id,
    _role,
    _uid,
)
from app.db.database import get_db_session
from app.services.payroll.cheque_cash_payment_service import ChequeCashPaymentService
from app.services.payroll.idempotency_service import get_optional_idempotency_key

router = APIRouter(tags=["Payroll v2 - Cheque & Cash Payments"])


def _ok(data: Any, message: str = "Operation successful") -> dict[str, Any]:
    return {"success": True, "data": data, "message": message}


def _cheque_dict(c) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "company_id": str(c.company_id),
        "employee_id": str(c.employee_id),
        "payroll_run_id": str(c.payroll_run_id),
        "payslip_id": str(c.payslip_id) if c.payslip_id else None,
        "company_bank_account_id": str(c.company_bank_account_id),
        "amount_paise": int(c.amount_paise),
        "cheque_number": c.cheque_number,
        "cheque_date": str(c.cheque_date),
        "issue_date": str(c.issue_date) if c.issue_date else None,
        "clearance_date": str(c.clearance_date) if c.clearance_date else None,
        "payment_reference": c.payment_reference,
        "bounce_reason": c.bounce_reason,
        "remarks": c.remarks,
        "status": c.status,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


def _cash_dict(c) -> dict[str, Any]:
    return {
        "id": str(c.id),
        "company_id": str(c.company_id),
        "employee_id": str(c.employee_id),
        "payroll_run_id": str(c.payroll_run_id),
        "payslip_id": str(c.payslip_id) if c.payslip_id else None,
        "amount_paise": int(c.amount_paise),
        "cash_voucher_number": c.cash_voucher_number,
        "payment_date": str(c.payment_date) if c.payment_date else None,
        "received_by": c.received_by,
        "receipt_attachment": c.receipt_attachment,
        "employee_acknowledgment": bool(c.employee_acknowledgment),
        "acknowledged_at": c.acknowledged_at.isoformat() if c.acknowledged_at else None,
        "reconciled_at": c.reconciled_at.isoformat() if c.reconciled_at else None,
        "compliance_warnings": c.compliance_warnings or [],
        "remarks": c.remarks,
        "status": c.status,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


class ChequePaymentCreateRequest(BaseModel):
    employee_id: uuid.UUID
    payroll_run_id: uuid.UUID
    company_bank_account_id: uuid.UUID
    amount_paise: int = Field(..., gt=0)
    cheque_number: str = Field(..., min_length=2, max_length=60)
    cheque_date: date
    remarks: Optional[str] = None


class ChequeIssueRequest(BaseModel):
    issue_date: Optional[date] = None
    payment_reference: Optional[str] = None


class ChequeClearRequest(BaseModel):
    clearance_date: Optional[date] = None
    payment_reference: Optional[str] = None


class ChequeBounceRequest(BaseModel):
    bounce_reason: str = Field(..., min_length=3)


class CashPaymentCreateRequest(BaseModel):
    employee_id: uuid.UUID
    payroll_run_id: uuid.UUID
    amount_paise: int = Field(..., gt=0)
    cash_voucher_number: str = Field(..., min_length=2, max_length=80)
    payment_date: Optional[date] = None
    remarks: Optional[str] = None


class CashPayRequest(BaseModel):
    payment_date: Optional[date] = None
    received_by: Optional[str] = None
    receipt_attachment: Optional[str] = None


class CashAcknowledgeRequest(BaseModel):
    received_by: Optional[str] = None


class RemarksOptionalRequest(BaseModel):
    remarks: Optional[str] = None


# ── CHEQUE ENDPOINTS ─────────────────────────────────────────────────────────

@router.post("/cheque-payments", status_code=status.HTTP_201_CREATED, summary="Create a draft cheque salary payment")
async def create_cheque_payment(
    payload: ChequePaymentCreateRequest,
    idempotency_key: Optional[str] = Depends(get_optional_idempotency_key),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_INITIATE)
    c_uuid = _require_tenant_id(claims)
    rec = await ChequeCashPaymentService.create_cheque_payment(
        db,
        company_id=c_uuid,
        employee_id=payload.employee_id,
        payroll_run_id=payload.payroll_run_id,
        company_bank_account_id=payload.company_bank_account_id,
        amount_paise=payload.amount_paise,
        cheque_number=payload.cheque_number,
        cheque_date=payload.cheque_date,
        remarks=payload.remarks,
        idempotency_key=idempotency_key,
        actor_id=_uid(claims),
        actor_role=_role(claims),
    )
    return _ok(_cheque_dict(rec), "Cheque payment created successfully")


@router.get("/cheque-payments", summary="List cheque salary payments")
async def list_cheque_payments(
    payrollRunId: Optional[uuid.UUID] = Query(None),
    employeeId: Optional[uuid.UUID] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_PAYMENT_INITIATE, PAYROLL_PAYMENT_RECONCILE)
    c_uuid = _require_tenant_id(claims)
    rows = await ChequeCashPaymentService.list_cheque_payments(
        db, company_id=c_uuid, payroll_run_id=payrollRunId, employee_id=employeeId, status_filter=status_filter
    )
    return _ok([_cheque_dict(r) for r in rows], "Cheque payments retrieved successfully")


@router.post("/cheque-payments/{paymentId}/submit-approval", summary="Submit cheque payment for approval")
async def submit_cheque_for_approval(paymentId: uuid.UUID, claims: Claims = None, db: AsyncSession = Depends(get_db_session)):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_INITIATE)
    rec = await ChequeCashPaymentService.transition_cheque(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="SUBMIT_APPROVAL",
        actor_id=_uid(claims), actor_role=_role(claims),
    )
    return _ok(_cheque_dict(rec), "Cheque submitted for approval")


@router.post("/cheque-payments/{paymentId}/approve", summary="Approve cheque payment (maker-checker)")
async def approve_cheque_payment(paymentId: uuid.UUID, claims: Claims = None, db: AsyncSession = Depends(get_db_session)):
    _require_payroll_permission(claims, PAYROLL_APPROVE)
    rec = await ChequeCashPaymentService.transition_cheque(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="APPROVE",
        actor_id=_uid(claims), actor_role=_role(claims),
    )
    return _ok(_cheque_dict(rec), "Cheque payment approved")


@router.post("/cheque-payments/{paymentId}/issue", summary="Mark cheque as issued")
async def issue_cheque_payment(
    paymentId: uuid.UUID, payload: Optional[ChequeIssueRequest] = None,
    claims: Claims = None, db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_INITIATE, PAYROLL_PAYMENT_RECONCILE)
    rec = await ChequeCashPaymentService.transition_cheque(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="ISSUE",
        actor_id=_uid(claims), actor_role=_role(claims),
        payload=payload.model_dump() if payload else {},
    )
    return _ok(_cheque_dict(rec), "Cheque marked as issued")


@router.post("/cheque-payments/{paymentId}/clear", summary="Mark issued cheque as cleared and settle payable balance")
async def clear_cheque_payment(
    paymentId: uuid.UUID, payload: Optional[ChequeClearRequest] = None,
    claims: Claims = None, db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_RECONCILE)
    rec = await ChequeCashPaymentService.transition_cheque(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="CLEAR",
        actor_id=_uid(claims), actor_role=_role(claims),
        payload=payload.model_dump() if payload else {},
    )
    return _ok(_cheque_dict(rec), "Cheque payment cleared and reconciled")


@router.post("/cheque-payments/{paymentId}/bounce", summary="Record bounced cheque")
async def bounce_cheque_payment(
    paymentId: uuid.UUID, payload: ChequeBounceRequest,
    claims: Claims = None, db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_RECONCILE)
    rec = await ChequeCashPaymentService.transition_cheque(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="BOUNCE",
        actor_id=_uid(claims), actor_role=_role(claims),
        payload=payload.model_dump(),
    )
    return _ok(_cheque_dict(rec), "Cheque payment marked as bounced")


@router.post("/cheque-payments/{paymentId}/cancel", summary="Cancel non-cleared cheque payment")
async def cancel_cheque_payment(
    paymentId: uuid.UUID, payload: Optional[RemarksOptionalRequest] = None,
    claims: Claims = None, db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_INITIATE, PAYROLL_PAYMENT_RECONCILE)
    rec = await ChequeCashPaymentService.transition_cheque(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="CANCEL",
        actor_id=_uid(claims), actor_role=_role(claims),
        payload=payload.model_dump() if payload else {},
    )
    return _ok(_cheque_dict(rec), "Cheque payment cancelled")


# ── CASH ENDPOINTS ───────────────────────────────────────────────────────────

@router.post("/cash-payments", status_code=status.HTTP_201_CREATED, summary="Create a draft cash salary voucher")
async def create_cash_payment(
    payload: CashPaymentCreateRequest,
    idempotency_key: Optional[str] = Depends(get_optional_idempotency_key),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_INITIATE)
    c_uuid = _require_tenant_id(claims)
    rec = await ChequeCashPaymentService.create_cash_payment(
        db,
        company_id=c_uuid,
        employee_id=payload.employee_id,
        payroll_run_id=payload.payroll_run_id,
        amount_paise=payload.amount_paise,
        cash_voucher_number=payload.cash_voucher_number,
        payment_date=payload.payment_date,
        remarks=payload.remarks,
        idempotency_key=idempotency_key,
        actor_id=_uid(claims),
        actor_role=_role(claims),
    )
    return _ok(_cash_dict(rec), "Cash payment voucher created successfully")


@router.get("/cash-payments", summary="List cash salary payments")
async def list_cash_payments(
    payrollRunId: Optional[uuid.UUID] = Query(None),
    employeeId: Optional[uuid.UUID] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_PAYMENT_INITIATE, PAYROLL_PAYMENT_RECONCILE)
    c_uuid = _require_tenant_id(claims)
    rows = await ChequeCashPaymentService.list_cash_payments(
        db, company_id=c_uuid, payroll_run_id=payrollRunId, employee_id=employeeId, status_filter=status_filter
    )
    return _ok([_cash_dict(r) for r in rows], "Cash payments retrieved successfully")


@router.post("/cash-payments/{paymentId}/submit-approval", summary="Submit cash payment for approval")
async def submit_cash_for_approval(paymentId: uuid.UUID, claims: Claims = None, db: AsyncSession = Depends(get_db_session)):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_INITIATE)
    rec = await ChequeCashPaymentService.transition_cash(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="SUBMIT_APPROVAL",
        actor_id=_uid(claims), actor_role=_role(claims),
    )
    return _ok(_cash_dict(rec), "Cash voucher submitted for approval")


@router.post("/cash-payments/{paymentId}/approve", summary="Approve cash payment (maker-checker)")
async def approve_cash_payment(paymentId: uuid.UUID, claims: Claims = None, db: AsyncSession = Depends(get_db_session)):
    _require_payroll_permission(claims, PAYROLL_APPROVE)
    rec = await ChequeCashPaymentService.transition_cash(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="APPROVE",
        actor_id=_uid(claims), actor_role=_role(claims),
    )
    return _ok(_cash_dict(rec), "Cash payment approved")


@router.post("/cash-payments/{paymentId}/pay", summary="Record cash salary disbursement")
async def pay_cash_payment(
    paymentId: uuid.UUID, payload: Optional[CashPayRequest] = None,
    claims: Claims = None, db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_INITIATE, PAYROLL_PAYMENT_RECONCILE)
    rec = await ChequeCashPaymentService.transition_cash(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="PAY",
        actor_id=_uid(claims), actor_role=_role(claims),
        payload=payload.model_dump() if payload else {},
    )
    return _ok(_cash_dict(rec), "Cash salary disbursement recorded")


@router.post("/cash-payments/{paymentId}/acknowledge", summary="Record employee acknowledgment for cash voucher")
async def acknowledge_cash_payment(
    paymentId: uuid.UUID, payload: Optional[CashAcknowledgeRequest] = None,
    claims: Claims = None, db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_RECONCILE, PAYROLL_PAYMENT_INITIATE)
    rec = await ChequeCashPaymentService.transition_cash(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="ACKNOWLEDGE",
        actor_id=_uid(claims), actor_role=_role(claims),
        payload=payload.model_dump() if payload else {},
    )
    return _ok(_cash_dict(rec), "Cash voucher acknowledged")


@router.post("/cash-payments/{paymentId}/reconcile", summary="Reconcile cash voucher")
async def reconcile_cash_payment(
    paymentId: uuid.UUID, claims: Claims = None, db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_RECONCILE)
    rec = await ChequeCashPaymentService.transition_cash(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="RECONCILE",
        actor_id=_uid(claims), actor_role=_role(claims),
    )
    return _ok(_cash_dict(rec), "Cash voucher reconciled")


@router.post("/cash-payments/{paymentId}/cancel", summary="Cancel non-paid cash voucher")
async def cancel_cash_payment(
    paymentId: uuid.UUID, payload: Optional[RemarksOptionalRequest] = None,
    claims: Claims = None, db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYMENT_INITIATE, PAYROLL_PAYMENT_RECONCILE)
    rec = await ChequeCashPaymentService.transition_cash(
        db, company_id=_require_tenant_id(claims), payment_id=paymentId, action="CANCEL",
        actor_id=_uid(claims), actor_role=_role(claims),
        payload=payload.model_dump() if payload else {},
    )
    return _ok(_cash_dict(rec), "Cash voucher cancelled")
