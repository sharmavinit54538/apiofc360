"""Company Bank Accounts router for Payroll v2."""

from __future__ import annotations

import uuid
from typing import Any, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.dependencies import Claims
from app.api.payroll.permissions import (
    PAYROLL_PAYMENT_INITIATE,
    PAYROLL_PAYMENT_RECONCILE,
    PAYROLL_READ,
    PAYROLL_SETTINGS_MANAGE,
    _require_payroll_permission,
    _require_tenant_id,
    _role,
    _uid,
)
from app.db.database import get_db_session
from app.services.payroll.company_bank_service import (
    DEFAULT_COMPANY_BANK_MODES,
    CompanyBankService,
)
from app.services.payroll.payment_batch_service import mask_bank_account

router = APIRouter(tags=["Payroll v2 - Company Bank"])


def _ok(data: Any, message: str = "Operation successful") -> dict[str, Any]:
    return {"success": True, "data": data, "message": message}


class CompanyBankAccountCreateRequest(BaseModel):
    bank_name: str = Field(..., min_length=2, max_length=100)
    account_number: str = Field(..., min_length=6, max_length=34)
    ifsc_code: str = Field(..., min_length=11, max_length=20)
    account_holder_name: str = Field(..., min_length=2, max_length=100)
    account_type: str = Field(default="CURRENT", max_length=30)
    bank_branch: Optional[str] = Field(default=None, max_length=100)
    bank_file_format: Optional[str] = Field(default=None, max_length=50)
    supported_payment_modes: list[str] = Field(default_factory=lambda: list(DEFAULT_COMPANY_BANK_MODES))
    is_primary: bool = False


class CompanyBankAccountUpdateRequest(BaseModel):
    bank_name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    account_number: Optional[str] = Field(default=None, min_length=6, max_length=34)
    ifsc_code: Optional[str] = Field(default=None, min_length=11, max_length=20)
    account_holder_name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    account_type: Optional[str] = Field(default=None, max_length=30)
    bank_branch: Optional[str] = Field(default=None, max_length=100)
    bank_file_format: Optional[str] = Field(default=None, max_length=50)
    supported_payment_modes: Optional[list[str]] = None
    is_primary: Optional[bool] = None
    is_active: Optional[bool] = None


def _serialize_company_bank_accounts(
    accounts: list[Any], meta_map: Optional[dict[str, dict[str, Any]]] = None
) -> list[dict[str, Any]]:
    meta_map = meta_map or {}
    out: list[dict[str, Any]] = []
    for acc in accounts:
        meta = meta_map.get(str(acc.id), {})
        modes = meta.get("supported_payment_modes") or getattr(acc, "supported_payment_modes", None) or list(DEFAULT_COMPANY_BANK_MODES)
        out.append({
            "id": str(acc.id),
            "company_id": str(acc.company_id),
            "bank_name": acc.bank_name,
            "bank_branch": meta.get("bank_branch"),
            "bank_file_format": meta.get("bank_file_format") or "NEFT",
            "account_number_masked": mask_bank_account(getattr(acc, "account_number", None)) or "••••",
            "ifsc_code": acc.ifsc_code,
            "account_holder_name": acc.account_holder_name,
            "account_type": getattr(acc, "account_type", "CURRENT") or "CURRENT",
            "currency": getattr(acc, "currency", "INR") or "INR",
            "supported_payment_modes": modes,
            "is_primary": acc.is_primary,
            "is_active": acc.is_active,
        })
    return out


# GET /api/v2/payroll/company-bank-accounts
@router.get("/company-bank-accounts", summary="Get tenant company bank accounts")
async def list_tenant_company_bank_accounts(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(
        claims, PAYROLL_READ, PAYROLL_PAYMENT_INITIATE, PAYROLL_PAYMENT_RECONCILE, PAYROLL_SETTINGS_MANAGE
    )
    tenant_id = _require_tenant_id(claims)
    accounts = await CompanyBankService.get_company_bank_accounts(db, company_id=tenant_id)
    meta_map = await CompanyBankService.get_bank_account_metadata(db, tenant_id)
    return _ok(_serialize_company_bank_accounts(accounts, meta_map), "Company bank accounts retrieved successfully")


@router.post("/company-bank-accounts", status_code=status.HTTP_201_CREATED, summary="Create a tenant company bank account")
async def create_tenant_company_bank_account(
    payload: CompanyBankAccountCreateRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    tenant_id = _require_tenant_id(claims)
    acc = await CompanyBankService.create_company_bank_account(
        db,
        company_id=tenant_id,
        bank_name=payload.bank_name,
        account_number=payload.account_number,
        ifsc_code=payload.ifsc_code,
        account_holder_name=payload.account_holder_name,
        account_type=payload.account_type,
        bank_branch=payload.bank_branch,
        supported_payment_modes=payload.supported_payment_modes,
        bank_file_format=payload.bank_file_format,
        is_primary=payload.is_primary,
        actor_id=_uid(claims),
        actor_role=_role(claims),
    )
    meta_map = await CompanyBankService.get_bank_account_metadata(db, tenant_id)
    return _ok(_serialize_company_bank_accounts([acc], meta_map)[0], "Company bank account created successfully")


@router.put("/company-bank-accounts/{accountId}", summary="Update a tenant company bank account")
@router.patch("/company-bank-accounts/{accountId}", summary="Update a tenant company bank account")
async def update_tenant_company_bank_account(
    accountId: uuid.UUID,
    payload: CompanyBankAccountUpdateRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    tenant_id = _require_tenant_id(claims)
    acc = await CompanyBankService.update_company_bank_account(
        db,
        company_id=tenant_id,
        account_id=accountId,
        updates=payload.model_dump(exclude_unset=True),
        actor_id=_uid(claims),
        actor_role=_role(claims),
    )
    meta_map = await CompanyBankService.get_bank_account_metadata(db, tenant_id)
    return _ok(_serialize_company_bank_accounts([acc], meta_map)[0], "Company bank account updated successfully")


@router.delete("/company-bank-accounts/{accountId}", summary="Deactivate a tenant company bank account")
async def delete_tenant_company_bank_account(
    accountId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    tenant_id = _require_tenant_id(claims)
    res = await CompanyBankService.deactivate_company_bank_account(
        db,
        company_id=tenant_id,
        account_id=accountId,
        actor_id=_uid(claims),
        actor_role=_role(claims),
    )
    return _ok(res, "Company bank account deactivated successfully")


# GET /api/v2/payroll/companies/{companyId}/bank-accounts
@router.get("/companies/{companyId}/bank-accounts", summary="Get company bank accounts")
async def get_company_bank_accounts(
    companyId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(
        claims, PAYROLL_READ, PAYROLL_PAYMENT_INITIATE, PAYROLL_PAYMENT_RECONCILE, PAYROLL_SETTINGS_MANAGE
    )
    tenant_id = _require_tenant_id(claims)
    if tenant_id != companyId:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Company '{companyId}' not found.",
        )
    accounts = await CompanyBankService.get_company_bank_accounts(db, company_id=companyId)
    meta_map = await CompanyBankService.get_bank_account_metadata(db, companyId)
    return _ok(_serialize_company_bank_accounts(accounts, meta_map), "Company bank accounts retrieved successfully")
