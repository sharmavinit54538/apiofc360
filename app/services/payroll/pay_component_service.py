"""Service for Pay Components catalogue, default Indian component templates, and safe formula validation."""

from __future__ import annotations

import logging
import uuid
from datetime import date
from typing import Any, List, Optional
from decimal import Decimal
from fastapi import HTTPException, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll_models import PayComponent
from app.schemas.payroll_v2.pay_components import PayComponentCreateRequest
from app.services.payroll.formula_evaluator import SafeFormulaEvaluator

logger = logging.getLogger(__name__)

DEFAULT_INDIAN_COMPONENTS = [
    {
        "code": "BASIC",
        "name": "Basic Salary",
        "type": "earning",
        "taxable": True,
        "statutory": False,
        "calculation_method": "percentage_of_ctc",
        "default_percentage": Decimal("0.50"),
        "formula_expr": None,
        "description": "Fundamental taxable wage component (50% of monthly CTC as per Indian Wage Code guidelines)",
    },
    {
        "code": "HRA",
        "name": "House Rent Allowance",
        "type": "earning",
        "taxable": True,
        "statutory": False,
        "calculation_method": "percentage_of_basic",
        "default_percentage": Decimal("0.40"),
        "formula_expr": "basic * 0.40",
        "description": "Housing allowance eligible for Section 10(13A) exemption under Old Tax Regime",
    },
    {
        "code": "SPECIAL_ALLOWANCE",
        "name": "Special Allowance",
        "type": "earning",
        "taxable": True,
        "statutory": False,
        "calculation_method": "formula",
        "default_percentage": None,
        "formula_expr": "max(0, (ctc / 12) - (basic + hra))",
        "description": "Balancing monthly taxable allowance to bridge total CTC",
    },
    {
        "code": "CONVEYANCE",
        "name": "Conveyance Allowance",
        "type": "earning",
        "taxable": True,
        "statutory": False,
        "calculation_method": "flat",
        "default_percentage": None,
        "formula_expr": None,
        "description": "Fixed transport and commute assistance",
    },
    {
        "code": "MEDICAL",
        "name": "Medical Allowance",
        "type": "earning",
        "taxable": True,
        "statutory": False,
        "calculation_method": "flat",
        "default_percentage": None,
        "formula_expr": None,
        "description": "Health and wellness monthly allowance",
    },
    {
        "code": "BONUS",
        "name": "Performance Bonus",
        "type": "earning",
        "taxable": True,
        "statutory": False,
        "calculation_method": "flat",
        "default_percentage": None,
        "formula_expr": None,
        "description": "Variable incentive or statutory bonus",
    },
    {
        "code": "PF_EMPLOYEE",
        "name": "Provident Fund (Employee)",
        "type": "deduction",
        "taxable": False,
        "statutory": True,
        "calculation_method": "formula",
        "default_percentage": Decimal("0.12"),
        "formula_expr": "min(basic, 15000) * 0.12",
        "description": "Mandatory EPFO employee contribution under EPF & MP Act 1952",
    },
    {
        "code": "ESI_EMPLOYEE",
        "name": "Employee State Insurance (Employee)",
        "type": "deduction",
        "taxable": False,
        "statutory": True,
        "calculation_method": "formula",
        "default_percentage": Decimal("0.0075"),
        "formula_expr": "round(gross * 0.0075)",
        "description": "ESIC employee contribution applicable for gross wages <= ₹21,000",
    },
    {
        "code": "PT",
        "name": "Professional Tax",
        "type": "deduction",
        "taxable": False,
        "statutory": True,
        "calculation_method": "flat",
        "default_percentage": None,
        "formula_expr": None,
        "description": "State-level profession tax deduction (e.g. Maharashtra ₹200/₹300)",
    },
    {
        "code": "LWF",
        "name": "Labour Welfare Fund (Employee)",
        "type": "deduction",
        "taxable": False,
        "statutory": True,
        "calculation_method": "flat",
        "default_percentage": None,
        "formula_expr": None,
        "description": "State labour board welfare contribution",
    },
    {
        "code": "TDS",
        "name": "Income Tax (TDS)",
        "type": "deduction",
        "taxable": False,
        "statutory": True,
        "calculation_method": "flat",
        "default_percentage": None,
        "formula_expr": None,
        "description": "Withholding tax deducted at source under Section 192",
    },
    {
        "code": "LOAN_RECOVERY",
        "name": "Salary Advance / Loan Recovery",
        "type": "deduction",
        "taxable": False,
        "statutory": False,
        "calculation_method": "flat",
        "default_percentage": None,
        "formula_expr": None,
        "description": "Monthly EMI recovery for company advances and loans",
    },
]


class PayComponentService:
    """Business logic for Pay Component definitions."""

    @classmethod
    async def _assert_no_duplicate_code(
        cls,
        session: AsyncSession,
        code: str,
        company_id: Optional[uuid.UUID],
        exclude_id: Optional[uuid.UUID] = None,
    ) -> None:
        clean_code = code.strip().upper()
        stmt = select(PayComponent).where(
            PayComponent.code == clean_code,
            PayComponent.is_active == True,  # noqa: E712
        )
        if company_id is not None:
            stmt = stmt.where(PayComponent.company_id == company_id)
        else:
            stmt = stmt.where(PayComponent.company_id.is_(None))
        existing = (await session.execute(stmt)).scalars().all()
        for row in existing:
            if exclude_id is None or row.id != exclude_id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Pay component code '{clean_code}' already exists for this organization.",
                )

    @classmethod
    async def _assert_no_circular_formula(
        cls,
        session: AsyncSession,
        *,
        target_code: str,
        formula_expr: str,
        company_id: Optional[uuid.UUID],
    ) -> None:
        target_key = target_code.strip().lower()
        stmt = select(PayComponent).where(PayComponent.is_active == True)  # noqa: E712
        if company_id is not None:
            stmt = stmt.where((PayComponent.company_id == company_id) | (PayComponent.company_id.is_(None)))
        all_comps = (await session.execute(stmt)).scalars().all()

        graph: dict[str, set[str]] = {}
        for c in all_comps:
            c_key = str(c.code or "").strip().lower()
            if c.calculation_method == "formula" and c.formula_expr:
                try:
                    graph[c_key] = SafeFormulaEvaluator.extract_variables(c.formula_expr)
                except ValueError:
                    graph[c_key] = set()
            else:
                graph.setdefault(c_key, set())

        refs = SafeFormulaEvaluator.extract_variables(formula_expr)
        graph[target_key] = refs

        # DFS from target_key to ensure it never reaches itself
        visited: set[str] = set()
        stack: list[tuple[str, list[str]]] = [(dep, [target_key, dep]) for dep in refs]
        while stack:
            node, path = stack.pop()
            if node == target_key:
                cycle_str = " -> ".join(p.upper() for p in path)
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Circular formula dependency detected: {cycle_str}",
                )
            if node in visited:
                continue
            visited.add(node)
            for nxt in graph.get(node, ()):
                stack.append((nxt, path + [nxt]))

    @classmethod
    async def list_components(
        cls, session: AsyncSession, company_id: Optional[uuid.UUID] = None
    ) -> List[PayComponent]:
        stmt = select(PayComponent).where(PayComponent.is_active == True)
        if company_id:
            stmt = stmt.where(
                (PayComponent.company_id == company_id) | (PayComponent.company_id.is_(None))
            )
        stmt = stmt.order_by(desc(PayComponent.created_at))
        components = list((await session.execute(stmt)).scalars().all())

        # If empty, seed standard default Indian components
        if not components:
            components = await cls.seed_default_indian_components(session, company_id=company_id)

        return components

    @classmethod
    async def get_component(
        cls, session: AsyncSession, component_id: uuid.UUID, company_id: Optional[uuid.UUID] = None
    ) -> PayComponent:
        stmt = select(PayComponent).where(PayComponent.id == component_id)
        if company_id is not None:
            stmt = stmt.where((PayComponent.company_id == company_id) | (PayComponent.company_id.is_(None)))
        comp = (await session.execute(stmt)).scalar_one_or_none()
        if not comp:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Pay component '{component_id}' not found.",
            )
        return comp

    @classmethod
    async def create_component(
        cls,
        session: AsyncSession,
        payload: PayComponentCreateRequest,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayComponent:
        clean_code = payload.code.strip().upper()
        await cls._assert_no_duplicate_code(session, clean_code, company_id)

        known_vars = ["basic", "ctc", "monthly_ctc", "gross", "hra", "special", "paid_days", "lop_days", "total_days"]
        existing_comps = await cls.list_components(session, company_id=company_id)
        for ec in existing_comps:
            known_vars.append(str(ec.code).lower())

        if payload.calculation_method == "formula":
            if not payload.formula_expr or not payload.formula_expr.strip():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="formulaExpr is required when calculationMethod is 'formula'.",
                )
            is_valid, err_msg = SafeFormulaEvaluator.validate_formula(payload.formula_expr, sample_variables=known_vars)
            if not is_valid:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid formula expression: {err_msg}",
                )
            await cls._assert_no_circular_formula(
                session,
                target_code=clean_code,
                formula_expr=payload.formula_expr,
                company_id=company_id,
            )

        component = PayComponent(
            id=uuid.uuid4(),
            company_id=company_id,
            code=clean_code,
            name=payload.name,
            type=payload.type,
            taxable=payload.taxable,
            statutory=payload.statutory,
            calculation_method=payload.calculation_method,
            default_percentage=payload.default_percentage,
            formula_expr=payload.formula_expr,
            description=payload.description,
            effective_date=payload.effective_date or date.today(),
            is_active=True,
        )
        session.add(component)
        await session.commit()
        await session.refresh(component)
        return component

    @classmethod
    async def update_component(
        cls,
        session: AsyncSession,
        component_id: uuid.UUID,
        payload: dict[str, Any],
        company_id: Optional[uuid.UUID] = None,
    ) -> PayComponent:
        comp = await cls.get_component(session, component_id, company_id=company_id)
        if company_id is not None and comp.company_id is not None and comp.company_id != company_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Pay component '{component_id}' not found.",
            )

        target_method = str(payload.get("calculation_method") or comp.calculation_method).lower()
        target_expr = payload.get("formula_expr") if "formula_expr" in payload else comp.formula_expr
        if target_method == "formula":
            if not target_expr or not str(target_expr).strip():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="formulaExpr is required when calculationMethod is 'formula'.",
                )
            known_vars = ["basic", "ctc", "monthly_ctc", "gross", "hra", "special", "paid_days", "lop_days", "total_days"]
            existing_comps = await cls.list_components(session, company_id=company_id)
            for ec in existing_comps:
                known_vars.append(str(ec.code).lower())
            is_valid, err_msg = SafeFormulaEvaluator.validate_formula(str(target_expr), sample_variables=known_vars)
            if not is_valid:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid formula expression: {err_msg}",
                )
            await cls._assert_no_circular_formula(
                session,
                target_code=str(payload.get("code") or comp.code),
                formula_expr=str(target_expr),
                company_id=company_id,
            )

        for key, value in payload.items():
            if hasattr(comp, key) and value is not None:
                setattr(comp, key, value)

        await session.commit()
        await session.refresh(comp)
        return comp

    @classmethod
    async def delete_component(
        cls, session: AsyncSession, component_id: uuid.UUID, company_id: Optional[uuid.UUID] = None
    ) -> dict[str, str]:
        comp = await cls.get_component(session, component_id, company_id=company_id)
        if company_id is not None and comp.company_id is not None and comp.company_id != company_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Pay component '{component_id}' not found.",
            )
        comp.is_active = False
        await session.commit()
        return {"message": f"Component {comp.code} deactivated successfully."}

    @classmethod
    async def seed_default_indian_components(
        cls, session: AsyncSession, company_id: Optional[uuid.UUID] = None
    ) -> List[PayComponent]:
        created: List[PayComponent] = []
        for item in DEFAULT_INDIAN_COMPONENTS:
            # Check if exists
            stmt = select(PayComponent).where(
                PayComponent.code == item["code"],
                (PayComponent.company_id == company_id) | (PayComponent.company_id.is_(None)),
            )
            existing = (await session.execute(stmt)).scalar_one_or_none()
            if not existing:
                comp = PayComponent(
                    id=uuid.uuid4(),
                    company_id=company_id,
                    code=item["code"],
                    name=item["name"],
                    type=item["type"],
                    taxable=item["taxable"],
                    statutory=item["statutory"],
                    calculation_method=item["calculation_method"],
                    default_percentage=item["default_percentage"],
                    formula_expr=item["formula_expr"],
                    description=item["description"],
                    effective_date=date.today(),
                    is_active=True,
                )
                session.add(comp)
                created.append(comp)

        if created:
            await session.commit()
            for c in created:
                await session.refresh(c)

        # Return full list
        return await cls.list_components(session, company_id=company_id)
