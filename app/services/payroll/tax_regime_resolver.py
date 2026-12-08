"""Centralized Income-tax regime resolution, validation, and audit helper.

Implements explicit precedence for FY 2026-27 (and historical FYs) under
Section 115BAC(6) / Income-tax Act, 2025:
  1. Valid active FY investment declaration (excluding REJECTED/CANCELLED).
  2. Employee tax profile (`EmployeeTaxInfo.tax_regime`).
  3. Employee master election (`Employee.tax_regime`).
  4. Active SalaryStructure election (`SalaryStructure.tax_regime`).
  5. Organization StatutoryComplianceConfig default (`default_tax_regime`).
  6. Statutory default (`NEW`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional
import uuid

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.payroll.audit_service import PayrollAuditService


PERMITTED_TAX_REGIMES = frozenset({"NEW", "OLD"})
INACTIVE_DECLARATION_STATUSES = frozenset({"REJECTED", "CANCELLED", "VOID", "REVOKED"})


@dataclass(frozen=True)
class TaxRegimeResolution:
    """Deterministic result of tax-regime resolution for a payroll period."""

    regime: str
    source: str
    financial_year: Optional[str] = None
    conflict_detected: bool = False
    conflict_detail: Optional[str] = None
    audit_note: str = ""


def normalize_tax_regime(value: Any, *, field_name: str = "tax_regime") -> Optional[str]:
    """Validate and normalize an explicit tax regime string; return None if unset."""
    if value is None:
        return None
    raw = str(value).strip().upper()
    if not raw:
        return None
    if raw not in PERMITTED_TAX_REGIMES:
        raise ValueError(
            f"Invalid {field_name} '{value}'. Only 'NEW' or 'OLD' tax regimes are legally permitted."
        )
    return raw


def resolve_tax_regime(
    *,
    declaration: Any = None,
    tax_info: Any = None,
    employee: Any = None,
    salary_structure: Any = None,
    payslip: Any = None,
    config: Any = None,
    financial_year: Optional[str] = None,
) -> TaxRegimeResolution:
    """Resolve authoritative income-tax regime with explicit legal precedence and conflict tracking."""
    decl_regime: Optional[str] = None
    decl_ignored_reason: Optional[str] = None
    if declaration is not None:
        decl_status = str(getattr(declaration, "status", "") or "").strip().upper()
        decl_raw = getattr(declaration, "tax_regime", None)
        decl_fy = getattr(declaration, "financial_year", None)
        if financial_year and decl_fy and str(decl_fy).strip() != str(financial_year).strip():
            decl_ignored_reason = f"Declaration FY '{decl_fy}' differs from payroll FY '{financial_year}'."
        elif decl_status in INACTIVE_DECLARATION_STATUSES:
            decl_ignored_reason = f"Declaration status '{decl_status}' is excluded from election."
        else:
            decl_regime = normalize_tax_regime(decl_raw, field_name="declaration.tax_regime")

    tax_info_regime = normalize_tax_regime(
        getattr(tax_info, "tax_regime", None) if tax_info is not None else None,
        field_name="tax_info.tax_regime",
    )
    emp_regime = normalize_tax_regime(
        getattr(employee, "tax_regime", None) if employee is not None else None,
        field_name="employee.tax_regime",
    )
    sal_regime = normalize_tax_regime(
        getattr(salary_structure, "tax_regime", None) if salary_structure is not None else None,
        field_name="salary_structure.tax_regime",
    )
    cfg_regime = normalize_tax_regime(
        getattr(config, "default_tax_regime", None) if config is not None else None,
        field_name="config.default_tax_regime",
    )
    payslip_regime = normalize_tax_regime(
        getattr(payslip, "tax_regime", None) if payslip is not None else None,
        field_name="payslip.tax_regime",
    )

    candidates: list[tuple[str, Optional[str]]] = [
        ("FY_DECLARATION", decl_regime),
        ("EMPLOYEE_TAX_PROFILE", tax_info_regime),
        ("EMPLOYEE_ELECTION", emp_regime),
        ("SALARY_STRUCTURE", sal_regime),
        ("FINALIZED_PAYSLIP", payslip_regime),
        ("ORGANIZATION_DEFAULT", cfg_regime),
        ("STATUTORY_DEFAULT", "NEW"),
    ]
    selected_source, selected_regime = next(
        ((src, val) for src, val in candidates if val is not None),
        ("STATUTORY_DEFAULT", "NEW"),
    )
    assert selected_regime in PERMITTED_TAX_REGIMES

    # Track explicit conflict when active employee elections disagree (excluding system defaults).
    explicit_elections: list[str] = []
    if decl_regime is not None:
        explicit_elections.append(f"DECLARATION={decl_regime}")
    if tax_info_regime is not None:
        explicit_elections.append(f"TAX_INFO={tax_info_regime}")
    if emp_regime is not None:
        explicit_elections.append(f"EMPLOYEE={emp_regime}")
    distinct_explicit = {
        v for v in (decl_regime, tax_info_regime, emp_regime) if v is not None
    }
    conflict_detected = len(distinct_elections) > 1 or bool(decl_ignored_reason)
    if sal_regime is not None and emp_regime is not None and sal_regime != emp_regime and decl_regime is None:
        # Note when salary_structure default differs from explicit Employee.tax_regime.
        explicit_elections.append(f"SALARY_STRUCTURE={sal_regime}")
        conflict_detected = True

    conflict_parts: list[str] = []
    if decl_ignored_reason:
        conflict_parts.append(decl_ignored_reason)
    if len(distinct_elections) > 1 or (
        sal_regime is not None and emp_regime is not None and sal_regime != emp_regime and decl_regime is None
    ):
        conflict_parts.append(" / ".join(explicit_elections))

    return TaxRegimeResolution(
        regime=selected_regime,
        source=selected_source,
        financial_year=financial_year,
        conflict_detected=conflict_detected,
        conflict_detail="; ".join(conflict_parts) if conflict_parts else None,
        audit_note=f"Resolved {selected_regime} from {selected_source}" + (
            f" (Conflict noted: {'; '.join(conflict_parts)})" if conflict_parts else ""
        ),
    )


def require_tax_election_authorization(
    *,
    actor_role: Optional[str],
    actor_employee_id: Optional[uuid.UUID] = None,
    target_employee_id: uuid.UUID,
) -> None:
    """Ensure only the employee themselves or authorized Payroll/Compliance/Org Admin modifies tax elections.

    Plain HR executives / team managers without payroll configuration authority
    cannot silently overwrite another employee's statutory income-tax regime.
    """
    norm_role = str(actor_role or "").strip().lower()
    if actor_employee_id is not None and actor_employee_id == target_employee_id:
        return
    authorized_admin_roles = {
        "org_owner",
        "organization_owner",
        "owner",
        "company_admin",
        "admin",
        "super_admin",
        "superadmin",
        "hr_admin",
        "payroll_admin",
        "finance_admin",
    }
    if norm_role not in authorized_admin_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Unauthorized tax regime election change: only the employee or an "
                "authorized Payroll/Finance/Organization Administrator may modify tax regime elections."
            ),
        )


async def record_tax_regime_change_audit(
    session: AsyncSession,
    *,
    company_id: Optional[uuid.UUID],
    employee_id: uuid.UUID,
    actor_id: Optional[uuid.UUID],
    actor_role: Optional[str],
    old_regime: Optional[str],
    new_regime: str,
    financial_year: Optional[str],
    reason: str = "Tax regime election updated",
) -> None:
    """Append an immutable payroll audit log record for tax regime transitions."""
    await PayrollAuditService.log_event(
        session=session,
        entity_type="EmployeeTaxRegime",
        entity_id=employee_id,
        action="TAX_REGIME_UPDATED",
        company_id=company_id,
        actor_id=actor_id,
        actor_role=actor_role,
        before_status=old_regime or "UNSET",
        after_status=new_regime,
        reason=f"[{financial_year or 'ALL_FY'}] {reason}",
    )
