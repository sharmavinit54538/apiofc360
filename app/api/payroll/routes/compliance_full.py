"""FastAPI Route Handlers for Enterprise Payroll Compliance Management System."""
from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.api.payroll.dependencies import DB, Claims
from app.api.payroll.permissions import (
    PAYROLL_PROCESS,
    PAYROLL_READ,
    PAYROLL_REPORTS,
    PAYROLL_SETTINGS_MANAGE,
    _require_payroll_permission,
    _require_tenant_id,
)
from app.api.payroll.responses import success_response
from app.core.proxy import client_ip
from app.schemas.auth import APIResponse
from app.schemas.payroll_compliance import (
    PayrollComplianceSchema,
    PayrollComplianceCreateSchema,
    PayrollComplianceUpdateSchema,
    GenerateChallanSchema,
    ValidateComplianceSchema,
)
from app.services.payroll_compliance_service import PayrollComplianceService

router = APIRouter()


def _comp_to_dict(c) -> dict:
    """Helper to convert PayrollCompliance model to dictionary."""
    return {
        "id": str(c.id),
        "company_id": str(c.company_id) if c.company_id else None,
        "compliance_name": c.compliance_name,
        "compliance_code": c.compliance_code,
        "category": c.category or "EPF",
        "description": c.description or "",
        "financial_year": c.financial_year or "2026-2027",
        "state": c.state or "ALL_INDIA",
        "status": c.status or "COMPLIANT",
        "filing_frequency": c.filing_frequency or "MONTHLY",
        "due_day_of_month": c.due_day_of_month or 15,
        "is_enabled": c.is_enabled,
        "auto_file": c.auto_file,
        "auto_remind": c.auto_remind,
        "compliance_score": c.compliance_score or 100,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


@router.get("/compliance/rules", response_model=APIResponse[dict], summary="List statutory compliance rules")
@router.head("/compliance/rules")
async def list_compliance_rules(
    category_filter: Optional[str] = Query(None, alias="category"),
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_REPORTS, PAYROLL_READ)
    co_id = _require_tenant_id(claims)
    rules = await PayrollComplianceService.list_compliance(db, company_id=co_id, category_filter=category_filter)
    items = [_comp_to_dict(r) for r in rules]
    return success_response({"items": items, "total": len(items)}, "Statutory compliance rules retrieved successfully.")


@router.get("/compliance/audit", response_model=APIResponse[List[dict]], summary="Get compliance audit log")
async def get_compliance_audit(
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[List[dict]]:
    _require_payroll_permission(claims, PAYROLL_REPORTS, PAYROLL_READ)
    co_id = _require_tenant_id(claims)
    logs = await PayrollComplianceService.get_audit_logs(db, company_id=co_id)
    return success_response(logs, "Compliance audit log retrieved.")


@router.get("/compliance/history", response_model=APIResponse[List[dict]], summary="Get compliance version history")
async def get_compliance_history(
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[List[dict]]:
    _require_payroll_permission(claims, PAYROLL_REPORTS, PAYROLL_READ)
    co_id = _require_tenant_id(claims)
    logs = await PayrollComplianceService.get_audit_logs(db, company_id=co_id)
    return success_response(logs, "Compliance version history retrieved.")


@router.get("/compliance/calendar", response_model=APIResponse[List[dict]], summary="Get statutory due dates calendar")
async def get_compliance_calendar(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[List[dict]]:
    _require_payroll_permission(claims, PAYROLL_REPORTS, PAYROLL_READ)
    co_id = _require_tenant_id(claims)
    today = date.today()
    target_month = month or today.month
    target_year = year or today.year

    rules = await PayrollComplianceService.list_compliance(db, company_id=co_id)
    events: List[dict] = []

    if rules:
        for r in rules:
            if hasattr(r, "is_enabled") and not r.is_enabled:
                continue
            due_day = getattr(r, "due_day_of_month", 15) or 15
            try:
                due_dt = date(target_year, target_month, min(due_day, 28))
            except Exception:
                due_dt = today

            days_diff = (due_dt - today).days
            if days_diff < 0:
                ev_status = "OVERDUE"
            elif days_diff <= 5:
                ev_status = "DUE_SOON"
            else:
                ev_status = "UPCOMING"

            events.append(
                {
                    "id": f"cal_{str(r.id)[:8]}",
                    "title": f"{r.compliance_name} ({r.compliance_code})",
                    "due_date": due_dt.strftime("%Y-%m-%d"),
                    "status": ev_status,
                    "category": r.category or "EPF",
                    "filing_frequency": r.filing_frequency or "MONTHLY",
                }
            )

    if not events:
        statutory_defaults = [
            ("EPFO ECR Filing & Challan", "EPF", 15),
            ("ESIC Monthly Contribution Return", "ESI", 15),
            ("Professional Tax Monthly Deposit", "PT", 20),
            ("TDS Salary Deposit (Challan 281)", "TDS", 7),
        ]
        for title, cat, due_day in statutory_defaults:
            due_dt = date(target_year, target_month, min(due_day, 28))
            days_diff = (due_dt - today).days
            ev_status = "DUE_SOON" if 0 <= days_diff <= 5 else ("OVERDUE" if days_diff < 0 else "UPCOMING")
            events.append(
                {
                    "id": f"cal_{cat.lower()}_{target_year}{target_month:02d}",
                    "title": title,
                    "due_date": due_dt.strftime("%Y-%m-%d"),
                    "status": ev_status,
                    "category": cat,
                    "filing_frequency": "MONTHLY",
                }
            )

    return success_response(events, "Statutory due dates calendar retrieved.")


@router.post("/compliance/validate", response_model=APIResponse[dict], summary="Run statutory compliance audit scan")
async def validate_statutory_compliance(
    payload: ValidateComplianceSchema = None,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_REPORTS, PAYROLL_PROCESS)
    co_id = _require_tenant_id(claims)
    res = await PayrollComplianceService.run_validation(db, company_id=co_id)
    return success_response(res, "Statutory compliance validation scan completed.")


@router.post("/compliance/challan", response_model=APIResponse[dict], summary="Generate EPFO ECR or ESIC Challan")
async def generate_statutory_challan(
    payload: GenerateChallanSchema,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_REPORTS, PAYROLL_PROCESS)
    co_id = _require_tenant_id(claims)
    challan = await PayrollComplianceService.generate_challan(
        db=db,
        challan_type=payload.challan_type,
        period_month=payload.period_month,
        period_year=payload.period_year,
        company_id=co_id,
    )
    return success_response({
        "id": str(challan.id),
        "challan_type": challan.challan_type,
        "trrn_number": challan.trrn_number,
        "total_amount": float(challan.total_amount),
        "employee_count": challan.employee_count,
        "status": challan.status,
        "file_payload": challan.file_payload,
    }, f"Statutory {challan.challan_type} generated successfully.")


@router.get("/compliance/{rule_id}", response_model=APIResponse[dict], summary="Get single compliance rule details")
async def get_compliance_rule_details(
    rule_id: uuid.UUID,
    claims: Claims = None,
    db: DB = None,
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_REPORTS, PAYROLL_READ)
    co_id = _require_tenant_id(claims)
    item = await PayrollComplianceService.get_compliance_by_id(db, rule_id, company_id=co_id)
    if not item:
        raise HTTPException(status_code=404, detail="Compliance rule not found.")
    return success_response(_comp_to_dict(item), "Compliance rule details retrieved.")


@router.post("/compliance", status_code=201, response_model=APIResponse[dict], summary="Create new statutory compliance rule")
async def create_compliance_rule(
    payload: PayrollComplianceCreateSchema,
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
        created = await PayrollComplianceService.create_compliance(
            db=db,
            data=payload.model_dump(),
            company_id=co_id,
            actor_email=actor_email,
            ip_address=ip_address,
            browser=browser
        )
        return success_response(_comp_to_dict(created), "Statutory compliance rule created successfully.")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
