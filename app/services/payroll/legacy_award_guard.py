"""Protect registered bonus/claim sources in cooperating legacy writers.
Caller must already authorize the actor and lock the scoped business row in the
same transaction. Never release ownership or restore financial balances here.
"""
from uuid import UUID
from fastapi import HTTPException
from sqlalchemy import select
from app.models.payroll_models import PayrollFinancialSource


def require_tenant(company_id):
    if not isinstance(company_id, UUID) or not company_id.int:
        raise HTTPException(403, "Explicit tenant context is required for financial writes.")


async def assert_award_mutable(session, row, company_id, kind):
    require_tenant(company_id)
    if row.company_id != company_id:
        raise HTTPException(404, "Financial source not found in tenant.")
    if kind not in {"BONUS_AWARD", "REIMBURSEMENT_CLAIM"}:
        raise ValueError("Unsupported award source")
    # Registry identity is tenant + type + source ID. Do not filter on employee:
    # an inconsistent registry employee must not make an existing source mutable.
    registered = await session.scalar(select(PayrollFinancialSource.id).where(
        PayrollFinancialSource.company_id == company_id,
        PayrollFinancialSource.source_type == kind,
        PayrollFinancialSource.source_id == row.id,
    ).with_for_update())
    if registered is not None or str(row.status or "").upper() == "FNF_POSTED":
        raise HTTPException(409, {"code": "FINANCIAL_SOURCE_OWNED",
            "message": "Registered financial source requires authorized reconciliation."})


async def lock_legacy_award(session, *, model, row_id, company_id, actor_id, actor_role, kind):
    """Internal legacy methods require explicit tenant and current authorized actor.

    Caller must still enforce the authenticated route's permission policy.
    """
    from app.models.user import User
    from app.models.employee import Employee
    from app.api.payroll.permissions import ROLE_DEFAULT_PAYROLL_PERMISSIONS, PAYROLL_APPROVE, PAYROLL_SALARY_MANAGE
    require_tenant(company_id)
    if not isinstance(actor_id, UUID) or not actor_id.int:
        raise HTTPException(403, 'Active organization actor required.')
    user = await session.scalar(select(User).where(User.id == actor_id, User.company_id == company_id,
        User.is_active.is_(True), User.is_deleted.is_(False)).execution_options(populate_existing=True))
    role = str(getattr(user.role, 'value', user.role)).lower() if user else ''
    allowed = ROLE_DEFAULT_PAYROLL_PERMISSIONS.get(role, ())
    if not user or role != actor_role or not ({PAYROLL_APPROVE, PAYROLL_SALARY_MANAGE} & set(allowed)):
        raise HTTPException(403, 'Active authorized organization actor required.')
    row = await session.scalar(select(model).join(Employee, Employee.id == model.employee_id).where(
        model.id == row_id, model.company_id == company_id, Employee.company_id == company_id,
        Employee.is_deleted.is_(False)).with_for_update(of=model).execution_options(populate_existing=True))
    if row is None:
        raise HTTPException(404, 'Financial source not found in organization.')
    await assert_award_mutable(session, row, company_id, kind)
    if row.pay_cycle_id is not None or has_claim_payment_evidence(row):
        raise HTTPException(409, 'Financial source has cycle, payment or deletion evidence; reconcile first.')
    return row


def has_claim_payment_evidence(row):
    return any(getattr(row, key, None) is not None for key in
        ('paid_at', 'paid_by', 'payment_reference', 'payment_method', 'deleted_at'))


async def guarded_cycle_award_totals(session, *, company_id, cycle_id, employee_ids, model, kind):
    """Scope and lock exact rows used by legacy cycle sums; no payment authority."""
    from app.services.payroll.fnf_remaining_source_evidence import exact_paise
    from decimal import Decimal
    require_tenant(company_id)
    totals = {}
    # Chunk to stay below PostgreSQL bind limits. Row locks stay until outer commit.
    employee_ids = sorted(set(employee_ids), key=str)
    for offset in range(0, len(employee_ids), 1000):
        rows = (await session.scalars(select(model).where(
            model.employee_id.in_(employee_ids[offset:offset+1000]),
            model.pay_cycle_id == cycle_id, model.status == 'QUEUED'
        ).order_by(model.id).with_for_update().execution_options(populate_existing=True))).all()
        for row in rows:
            await assert_award_mutable(session, row, company_id, kind)
            if has_claim_payment_evidence(row) or (kind == 'REIMBURSEMENT_CLAIM' and
                    (row.payout_mode != 'CYCLE' or row.currency != 'INR')):
                raise HTTPException(409, 'Queued source has unresolved payment or currency evidence.')
            try:
                amount = exact_paise(row.amount, 'queued award')
                if amount <= 0: raise ValueError('nonpositive award')
            except (TypeError, ValueError, ArithmeticError) as exc:
                raise HTTPException(409, 'Invalid queued source amount.') from exc
            totals[row.employee_id] = totals.get(row.employee_id, Decimal('0')) + Decimal(amount)/100
    return totals
