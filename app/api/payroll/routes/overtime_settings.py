"""FastAPI Route Handlers for Enterprise Overtime Management System Settings."""
from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.api.payroll.dependencies import DB, Claims
from app.api.payroll.permissions import (
    PAYROLL_CALCULATE,
    PAYROLL_PROCESS,
    PAYROLL_READ,
    PAYROLL_SETTINGS_MANAGE,
    _require_payroll_permission,
    _require_tenant_id,
)
from app.api.payroll.responses import success_response
from app.core.proxy import client_ip
from app.schemas.auth import APIResponse
from app.schemas.overtime_setting import (
    PayrollOvertimeSettingSchema,
    PayrollOvertimeUpdateSchema,
    CalculateOvertimeSchema,
)
from app.services.overtime_setting_service import OvertimeSettingService
from app.models.employee import Employee
from app.models.payroll import OvertimeEntry
from sqlalchemy import select

router = APIRouter()


def _setting_to_dict(s) -> dict:
    """Helper to convert PayrollOvertimeSetting model to dictionary."""
    return {
        "id": str(s.id),
        "company_id": str(s.company_id) if s.company_id else None,
        "overtime_enabled": s.overtime_enabled,
        "overtime_code": s.overtime_code,
        "calc_method": s.calc_method or "HOURLY_MULTIPLIER",
        "standard_multiplier": float(s.standard_multiplier or 1.5),
        "weekend_multiplier": float(s.weekend_multiplier or 1.5),
        "holiday_multiplier": float(s.holiday_multiplier or 2.0),
        "night_shift_multiplier": float(s.night_shift_multiplier or 1.25),
        "emergency_multiplier": float(s.emergency_multiplier or 2.5),
        "min_hours_per_day": float(s.min_hours_per_day or 1.0),
        "max_hours_per_day": float(s.max_hours_per_day or 4.0),
        "max_hours_per_week": float(s.max_hours_per_week or 16.0),
        "max_hours_per_month": float(s.max_hours_per_month or 50.0),
        "auto_approval_enabled": s.auto_approval_enabled,
        "auto_approval_threshold_hours": float(s.auto_approval_threshold_hours or 2.0),
        "require_manager_approval": s.require_manager_approval,
        "comp_off_enabled": s.comp_off_enabled,
        "comp_off_expiry_days": s.comp_off_expiry_days or 90,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }


@router.get("/overtime/settings", response_model=APIResponse[dict], summary="Get company overtime policy settings")
@router.head("/overtime/settings")
async def get_overtime_settings(
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    setting = await OvertimeSettingService.get_settings(db, company_id=co_id)
    return success_response(_setting_to_dict(setting), "Overtime policy settings retrieved.")


@router.put("/overtime/settings", response_model=APIResponse[dict], summary="Update company overtime policy settings")
async def update_overtime_settings(
    payload: PayrollOvertimeUpdateSchema,
    request: Request = None,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    actor_email = (claims.get("email") if claims else None) or ""
    ip_address = client_ip(request)
    browser = request.headers.get("user-agent", "Dashboard Web") if request else "Dashboard Web"

    try:
        updated = await OvertimeSettingService.update_settings(
            db=db,
            payload=payload.model_dump(exclude_unset=True),
            company_id=co_id,
            actor_email=actor_email,
            ip_address=ip_address,
            browser=browser
        )
        return success_response(_setting_to_dict(updated), "Overtime policy settings updated successfully.")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/overtime/calculate", response_model=APIResponse[dict], summary="Calculate live overtime pay")
async def calculate_overtime(
    payload: CalculateOvertimeSchema,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_CALCULATE, PAYROLL_READ)
    co_id = _require_tenant_id(claims)
    emp_uuid: Optional[uuid.UUID] = None
    if payload.employee_id:
        try:
            emp_uuid = uuid.UUID(str(payload.employee_id))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid employee_id.") from exc

    eff_month = payload.period_month
    eff_year = payload.period_year
    if payload.period_id and (eff_month is None or eff_year is None):
        try:
            p_uuid = uuid.UUID(str(payload.period_id))
            from app.models.payroll_models import PayrollPeriod

            period = (
                await db.execute(
                    select(PayrollPeriod).where(
                        PayrollPeriod.id == p_uuid,
                        PayrollPeriod.company_id == co_id,
                    )
                )
            ).scalar_one_or_none()
            if period is not None:
                eff_month = eff_month or getattr(period, "period_month", None)
                eff_year = eff_year or getattr(period, "period_year", None)
        except ValueError:
            pass

    eff_hours = payload.overtime_hours if payload.overtime_hours is not None else (payload.units if payload.units is not None else 0.0)

    # Fast-path when explicit unit rate is supplied (e.g. Variable Inputs / Calculator UI)
    if payload.rate_per_unit is not None or payload.rate_per_unit_paise is not None:
        rate_dec = (
            Decimal(str(payload.rate_per_unit))
            if payload.rate_per_unit is not None
            else (Decimal(int(payload.rate_per_unit_paise)) / Decimal("100"))
        )
        hrs_dec = Decimal(str(eff_hours))
        total_dec = (hrs_dec * rate_dec).quantize(Decimal("0.01"))
        return success_response(
            {
                "basic_salary": float(payload.basic_salary or 0.0),
                "overtime_hours": float(hrs_dec),
                "ot_type": (payload.ot_type or "STANDARD").upper(),
                "basis_source": "explicit_rate",
                "hourly_rate": float(rate_dec.quantize(Decimal("0.01"))),
                "hourly_rate_decimal": str(rate_dec.quantize(Decimal("0.01"))),
                "multiplier": 1.0,
                "total_overtime_pay": float(total_dec),
                "total_overtime_pay_decimal": str(total_dec),
                "amount_paise": int((total_dec * 100).to_integral_value()),
                "formula": f"{hrs_dec} units * {rate_dec}",
            },
            "Overtime payout calculated successfully.",
        )

    try:
        result = await OvertimeSettingService.calculate_overtime_pay(
            db=db,
            basic_salary=payload.basic_salary,
            overtime_hours=eff_hours,
            company_id=co_id,
            ot_type=payload.ot_type,
            working_days=payload.working_days_in_month,
            hours_per_day=payload.working_hours_per_day,
            employee_id=emp_uuid,
            period_month=eff_month,
            period_year=eff_year,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return success_response(result, "Overtime payout calculated successfully.")


@router.post("/overtime/request", response_model=APIResponse[dict], summary="Submit employee overtime request")
async def create_overtime_request(
    payload: dict,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_PROCESS, PAYROLL_CALCULATE)
    company_id = _require_tenant_id(claims)
    try:
        employee_id = uuid.UUID(str(payload.get("employee_id") or payload.get("employeeId")))
        hours = Decimal(str(payload.get("overtime_hours", payload.get("overtimeHours"))))
        month = int(payload.get("period_month", payload.get("periodMonth")))
        year = int(payload.get("period_year", payload.get("periodYear")))
    except (ValueError, TypeError, InvalidOperation):
        raise HTTPException(status_code=422, detail="Valid employee_id, overtime_hours, period_month and period_year are required.")
    if not hours.is_finite() or hours <= 0 or not 1 <= month <= 12 or not 2000 <= year <= 2200:
        raise HTTPException(status_code=422, detail="Invalid overtime hours or period.")
    owned = (await db.execute(select(Employee.id).where(Employee.id == employee_id, Employee.company_id == company_id))).scalar_one_or_none()
    if owned is None:
        raise HTTPException(status_code=404, detail="Employee not found.")
    existing = (await db.execute(select(OvertimeEntry).where(
        OvertimeEntry.employee_id == employee_id, OvertimeEntry.company_id == company_id,
        OvertimeEntry.period_month == month, OvertimeEntry.period_year == year,
    ))).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="Overtime request already exists for this employee and period.")
    entry = OvertimeEntry(company_id=company_id, employee_id=employee_id,
                          period_month=month, period_year=year, ot_hours=hours,
                          status="PENDING", remarks=payload.get("reason"))
    db.add(entry)
    await db.commit()
    await db.refresh(entry)
    res = {"id": str(entry.id), "status": entry.status, "employee_id": str(entry.employee_id),
           "overtime_hours": float(entry.ot_hours), "reason": entry.remarks,
           "period_month": entry.period_month, "period_year": entry.period_year,
           "created_at": entry.created_at.isoformat()}
    return success_response(res, "Overtime request submitted for manager approval.")


@router.get("/overtime/history", response_model=APIResponse[List[dict]], summary="Get overtime policy history")
async def get_overtime_history(
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[List[dict]]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    logs = await OvertimeSettingService.get_audit_logs(db, company_id=co_id)
    return success_response(logs, "Overtime policy history retrieved.")


@router.get("/overtime/audit", response_model=APIResponse[List[dict]], summary="Get overtime policy audit logs")
async def get_overtime_audit(
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[List[dict]]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SETTINGS_MANAGE)
    co_id = _require_tenant_id(claims)
    logs = await OvertimeSettingService.get_audit_logs(db, company_id=co_id)
    return success_response(logs, "Overtime policy audit logs retrieved.")
