"""Canonical Payroll v2 Configuration Router (General, Banking, Attendance/OT, Approval & History)."""

from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.dependencies import Claims
from app.api.payroll.permissions import (
    PAYROLL_READ,
    PAYROLL_SETTINGS_MANAGE,
    _require_payroll_permission,
    _require_tenant_id,
    _role,
    _uid,
)
from app.api.payroll.routes.settings import _model_to_dict
from app.core.proxy import client_ip
from app.db.database import get_db_session
from app.schemas.payroll_settings import PayrollSettingsUpdateSchema, SettingsResetPayload
from app.services.payroll_settings_service import PayrollSettingsService

router = APIRouter(tags=["Payroll v2 - Configuration"])


def _ok(data: Any, message: str = "Operation successful") -> dict[str, Any]:
    return {"success": True, "data": data, "message": message}


def _config_v2_payload(model: Any) -> dict[str, Any]:
    flat = _model_to_dict(model)
    settings_data = flat.get("settings_data") or {}
    banking_meta = settings_data.get("banking") if isinstance(settings_data.get("banking"), dict) else {}
    return {
        **flat,
        "sections": {
            "general": {
                "payroll_frequency": flat["pay_cycle_type"],
                "payroll_processing_day": flat["payroll_end_day"],
                "salary_payment_date": flat["salary_payment_date"],
                "payroll_cutoff_date": flat["cutoff_date"],
                "financial_year_start": flat["financial_year_start"],
                "currency": flat["currency"],
                "working_days_policy": flat["working_days_policy"],
                "rounding_policy": flat["rounding_policy"],
            },
            "banking": {
                "bank_name": flat["bank_name"],
                "bank_ifsc": flat["bank_ifsc"],
                "default_payment_mode": flat["salary_transfer_format"],
                "bank_branch": banking_meta.get("bank_branch"),
                "account_holder_name": banking_meta.get("account_holder_name"),
                "bank_file_format": banking_meta.get("bank_file_format") or flat["salary_transfer_format"],
                "cash_payment_warning_threshold_paise": flat["cash_payment_warning_threshold_paise"],
            },
            "attendance_overtime": {
                "overtime_enabled": flat["overtime_enabled"],
                "overtime_weekend_enabled": flat["overtime_weekend_enabled"],
                "overtime_holiday_enabled": flat["overtime_holiday_enabled"],
                "overtime_multiplier_weekend": flat["overtime_multiplier_weekend"],
                "overtime_multiplier_holiday": flat["overtime_multiplier_holiday"],
                "overtime_multiplier_night": flat["overtime_multiplier_night"],
                "hourly_salary_basis": flat["hourly_salary_basis"],
                "lop_basis": flat["lop_basis"],
            },
            "approval": {
                "payroll_maker_checker_enforced": flat["payroll_maker_checker_enforced"],
                "approval_levels": flat["approval_levels"],
                "allow_reopen_finalized_payroll": flat["allow_reopen_finalized_payroll"],
                "payment_approval_required": flat["payment_approval_required"],
                "auto_lock_payroll": flat["auto_lock_payroll"],
            },
        },
    }


@router.get("/config", summary="Get active tenant payroll configuration")
async def get_payroll_config_v2(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    company_id = _require_tenant_id(claims)
    cfg = await PayrollSettingsService.get_active_settings(db, company_id=company_id)
    return _ok(_config_v2_payload(cfg), "Payroll configuration retrieved successfully.")


@router.put("/config", summary="Update tenant payroll configuration")
@router.patch("/config", summary="Partially update tenant payroll configuration")
async def update_payroll_config_v2(
    payload: dict[str, Any] = Body(...),
    request: Request = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    company_id = _require_tenant_id(claims)
    actor_email = (claims.get("email") if claims else None) or "system_admin@ofc360.local"
    actor_role = _role(claims) or "ADMIN"
    ip_addr = client_ip(request) if request else "127.0.0.1"
    user_agent = request.headers.get("user-agent", "API") if request else "API"

    # Flatten known section aliases before schema validation
    normalized = dict(payload or {})
    aliases = {
        "payroll_frequency": "pay_cycle_type",
        "payroll_processing_day": "payroll_end_day",
        "payroll_cutoff_date": "cutoff_date",
        "default_payment_mode": "salary_transfer_format",
    }
    for src_sec in ("general", "banking", "attendance_overtime", "approval"):
        if isinstance(normalized.get(src_sec), dict):
            sec_dict = dict(normalized[src_sec])
            for alias_k, target_k in aliases.items():
                if alias_k in sec_dict and target_k not in sec_dict:
                    sec_dict[target_k] = sec_dict.pop(alias_k)
            normalized[src_sec] = sec_dict
            for k, v in sec_dict.items():
                if k in PayrollSettingsUpdateSchema.model_fields and k not in normalized:
                    normalized[k] = v

    for alias_k, target_k in aliases.items():
        if alias_k in normalized and target_k not in normalized:
            normalized[target_k] = normalized.pop(alias_k)

    schema_inputs = {k: v for k, v in normalized.items() if k in PayrollSettingsUpdateSchema.model_fields}
    try:
        validated = PayrollSettingsUpdateSchema(**schema_inputs).model_dump(exclude_unset=True)
        normalized.update(validated)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "VALIDATION_ERROR", "errors": exc.errors()},
        ) from exc

    updated = await PayrollSettingsService.update_settings(
        db=db,
        payload=normalized,
        actor_id=_uid(claims),
        actor_role=actor_role,
        actor_email=actor_email,
        ip_address=ip_addr,
        user_agent=user_agent,
        company_id=company_id,
    )
    return _ok(_config_v2_payload(updated), "Payroll configuration updated successfully.")


@router.get("/config/history", summary="Get payroll configuration revision history")
async def get_payroll_config_history_v2(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    company_id = _require_tenant_id(claims)
    history = await PayrollSettingsService.get_history(db, company_id=company_id)
    return _ok(history, "Payroll configuration revision history retrieved.")


@router.get("/config/audit", summary="Get payroll configuration audit logs")
async def get_payroll_config_audit_v2(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    company_id = _require_tenant_id(claims)
    logs = await PayrollSettingsService.get_audit_logs(db, company_id=company_id)
    return _ok(logs, "Payroll configuration audit log retrieved.")


@router.post("/config/reset", summary="Reset payroll configuration to statutory defaults")
async def reset_payroll_config_v2(
    payload: Optional[SettingsResetPayload] = None,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    company_id = _require_tenant_id(claims)
    reason = payload.reason if payload else "Reset settings to default compliance presets"
    cfg = await PayrollSettingsService.reset_to_defaults(db, reason=reason, company_id=company_id)
    return _ok(_config_v2_payload(cfg), "Payroll configuration reset to defaults.")
