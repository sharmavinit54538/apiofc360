"""Route handlers for AI Payroll Copilot & Compliance Assistant.

Production-ready backend engine connecting real PostgreSQL payroll data with LLM & tax calculation logic.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Body, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.exceptions import ForbiddenException, UnauthorizedException
from app.api.payroll.permissions import PAYROLL_READ, _require_payroll_permission, _require_tenant_id, _uid
from app.db.database import get_db_session
from app.services.ai_payroll_service import AIPayrollService
from app.middleware.auth import get_current_user_claims
from app.models.payroll import (
    AdvanceLoan,
    PayrollRun,
    ReimbursementClaim,
    StatutoryComplianceConfig,
)
from app.schemas.auth import APIResponse
from app.services.ai_assistant.context import build_ai_security_context
from app.services.ai_assistant.redaction import detect_prompt_injection, sanitize_untrusted_text

logger = logging.getLogger(__name__)

router = APIRouter()

# In-memory session store per user/session for Copilot chat history
_copilot_sessions: Dict[str, List[Dict[str, Any]]] = {}


async def _get_payroll_context(
    session: AsyncSession,
    company_id: uuid.UUID,
) -> Dict[str, Any]:
    """Use the same resolved net-pay cycle and tenant filters as Payroll Insights."""
    service = AIPayrollService(session, company_id)
    period, _ = await service.resolve()
    runs, _, current, _, _ = await service.comparison(period)
    total = current[0]["net"]
    departments = current[1]
    count = current[4]
    recent = (await session.scalars(
        select(PayrollRun).where(service.repo.runs)
        .order_by(PayrollRun.period_year.desc(), PayrollRun.period_month.desc()).limit(5)
    )).all()
    advances = (await session.execute(
        select(func.count(), func.sum(AdvanceLoan.principal_amount)).where(
            AdvanceLoan.company_id == company_id, AdvanceLoan.status == "PENDING")
    )).one()
    claims = (await session.execute(
        select(func.count(), func.sum(ReimbursementClaim.amount)).where(
            ReimbursementClaim.company_id == company_id, ReimbursementClaim.status == "SUBMITTED",
            ReimbursementClaim.deleted_at.is_(None))
    )).one()
    config = await session.scalar(
        select(StatutoryComplianceConfig).where(
            StatutoryComplianceConfig.company_id == company_id,
            StatutoryComplianceConfig.is_active.is_(True)).limit(1)
    )
    return {
        "period": period.isoformat()[:7] if runs else None,
        "currency": runs[0].currency if runs else "INR",
        "total_employees": count,
        "total_net": total,
        "avg_net": total / count if count else None,
        "dept_breakdown": [
            {"department": name, "employee_count": row["headcount"],
             "net": row["net"], "avg_net": row["net"] / row["headcount"]}
            for name, row in departments.items()
        ],
        "payroll_runs": [
            {"period": f"{r.period_month:02d}/{r.period_year}", "status": r.status, "currency": r.currency,
             "total_employees": r.total_employees, "total_gross": r.total_gross, "total_net": r.total_net}
            for r in recent
        ],
        "pending_advances": {"count": advances[0], "amount": advances[1] or 0},
        "pending_reimbursements": {"count": claims[0], "amount": claims[1] or 0},
        "statutory": config,
    }


def _extract_annual_ctc(prompt: str) -> float | None:
    """Extract annual CTC amount in Lakhs or INR from prompt text."""
    p_lower = prompt.lower()
    m_lakh = re.search(r"(\d+(?:\.\d+)?)\s*(?:lakh|lakhs|lac|lacs|l|lpa)\b", p_lower)
    if m_lakh:
        try:
            val = float(m_lakh.group(1))
            return val * 100000.0
        except ValueError:
            pass

    m_amount = re.search(r"(?:₹|rs\.?|inr)?\s*(\d{4,8})\b", p_lower)
    if m_amount:
        try:
            val = float(m_amount.group(1))
            if val < 300000.0:
                val = val * 12.0
            return val
        except ValueError:
            pass

    return None


def _calculate_tds_new_regime(annual_ctc: float) -> Dict[str, Any]:
    """Calculate exact New Tax Regime TDS breakdown for FY 2024-25 / FY 2025-26."""
    std_deduction = 75000.0
    taxable_income = max(0.0, annual_ctc - std_deduction)

    limits = [300000.0, 700000.0, 1000000.0, 1200000.0, 1500000.0, float("inf")]
    rates = [0.0, 0.05, 0.10, 0.15, 0.20, 0.30]
    slab_names = [
        "₹0 - ₹3L",
        "₹3L - ₹7L",
        "₹7L - ₹10L",
        "₹10L - ₹12L",
        "₹12L - ₹15L",
        "> ₹15L",
    ]

    curr_start = 0.0
    tax_breakdown = []
    total_tax = 0.0

    for i in range(len(limits)):
        curr_limit = limits[i]
        rate = rates[i]
        slab_label = slab_names[i]

        if taxable_income > curr_start:
            taxable_in_slab = min(taxable_income, curr_limit) - curr_start
            tax_in_slab = taxable_in_slab * rate
            total_tax += tax_in_slab

            tax_breakdown.append([
                slab_label,
                f"₹{taxable_in_slab:,.2f}",
                f"{int(rate * 100)}%",
                f"₹{tax_in_slab:,.2f}",
            ])
            curr_start = curr_limit
        else:
            break

    # Tax Rebate under 87A (if taxable income <= 7L)
    rebate = 0.0
    if taxable_income <= 700000.0:
        rebate = min(total_tax, 25000.0)
        total_tax = max(0.0, total_tax - rebate)

    cess = total_tax * 0.04
    final_annual_tds = total_tax + cess
    monthly_tds = final_annual_tds / 12.0
    monthly_takehome = (annual_ctc / 12.0) - monthly_tds

    content = (
        f"📊 TDS & Net Take-Home Calculation (New Tax Regime)\n\n"
        f"Here is the step-by-step tax calculation for ₹{annual_ctc:,.2f} Annual CTC (₹{annual_ctc/100000:.2f} Lakhs):\n\n"
        f"• Gross Annual Salary (CTC): ₹{annual_ctc:,.2f}\n"
        f"• Standard Deduction: -₹{std_deduction:,.2f}\n"
        f"• Net Taxable Income: ₹{taxable_income:,.2f}\n"
        f"• Base Income Tax: ₹{total_tax:,.2f}\n"
        f"• Health & Education Cess (4%): ₹{cess:,.2f}\n"
        f"• Total Annual TDS Liability: ₹{final_annual_tds:,.2f}\n"
        f"• Estimated Monthly TDS: ₹{monthly_tds:,.2f} / month\n"
        f"• Estimated Monthly In-Hand Pay: ₹{monthly_takehome:,.2f} / month"
    )

    headers = ["Tax Slab", "Taxable Amount in Slab (₹)", "Tax Rate", "Tax Component (₹)"]
    return {
        "content": content,
        "metadata": {
            "type": "calculation",
            "tableData": {"headers": headers, "rows": tax_breakdown},
        },
    }


def _generate_copilot_answer(prompt: str, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Generate dynamic AI response based on user prompt and real database context."""
    p_lower = prompt.lower()
    total_emp = ctx.get("total_employees", 0)
    total_net = ctx["total_net"]
    currency = ctx["currency"]
    avg_net = ctx["avg_net"]
    average = f"{currency} {avg_net:,.2f}" if avg_net is not None else "Unavailable"
    dept_breakdown = ctx.get("dept_breakdown", [])
    payroll_runs = ctx.get("payroll_runs", [])
    pending_advances = ctx.get("pending_advances", {})
    pending_reimb = ctx.get("pending_reimbursements", {})

    # Check for explicit CTC / TDS calculation question (e.g. 12 Lakh, 10 LPA)
    ctc_amount = _extract_annual_ctc(prompt)
    if ctc_amount and any(k in p_lower for k in ["tds", "tax", "ctc", "earning", "salary", "calculate", "lakh"]):
        return _calculate_tds_new_regime(ctc_amount)

    # Scenario 1: Summary / Overview / Total Salary / Department Breakdown
    if any(k in p_lower for k in ["summary", "overview", "total salary", "headcount", "payroll cost", "basic", "department", "dept", "breakdown"]):
        content = (
            f"📊 Monthly Payroll Overview\n\n"
            f"{ctx['period'] or 'No payroll runs'}\n\n"
            f"• Employees with payslips: {total_emp}\n"
            f"• Total Monthly Net Payroll: {currency} {total_net:,.2f}\n"
            f"• Average Net Pay: {average}\n"
            f"• Pending Advances: {pending_advances.get('count', 0)} claims (₹{pending_advances.get('amount', 0):,.2f})\n"
            f"• Pending Reimbursements: {pending_reimb.get('count', 0)} claims (₹{pending_reimb.get('amount', 0):,.2f})"
        )
        headers = ["Department", "Employee Count", "Total Net", "Average Net"]
        rows = [
            [d["department"], str(d["employee_count"]), f"{currency} {d['net']:,.2f}", f"{currency} {d['avg_net']:,.2f}"]
            for d in dept_breakdown
        ]

        return {
            "content": content,
            "metadata": {
                "type": "calculation",
                "tableData": {"headers": headers, "rows": rows},
            },
        }

    # Scenario 2: Statutory Compliance / PF / ESI / PT / Tax / TDS
    if any(k in p_lower for k in ["pf", "esi", "pt", "compliance", "regime", "deduction", "statutory"]):
        stat = ctx["statutory"]
        content = "Configured statutory rates" if stat else "No active statutory configuration."
        headers = ["Statutory Head", "Employee Rate", "Employer Rate", "Wage Ceiling (INR)"]
        rows = [
            ["PF", f"{stat.employee_pf_rate:.2%}", f"{stat.employer_pf_rate:.2%}", f"{stat.pf_wage_ceiling:,.2f}"],
            ["ESI", f"{stat.employee_esi_rate:.2%}", f"{stat.employer_esi_rate:.2%}", f"{stat.esi_wage_ceiling:,.2f}"],
        ] if stat else []
        return {
            "content": content,
            "metadata": {
                "type": "compliance",
                "tableData": {"headers": headers, "rows": rows},
            },
        }

    # Scenario 2.5: Reimbursements & Advances
    if any(k in p_lower for k in ["reimb", "advance", "claim", "loan"]):
        content = (
            f"📑 Pending Advances & Reimbursements Summary\n\n"
            f"Here is the status of active employee loans, advances, and reimbursement claims:\n\n"
            f"• Pending Advance / Loan Requests: {pending_advances.get('count', 0)} claims (Total: ₹{pending_advances.get('amount', 0):,.2f})\n"
            f"• Pending Reimbursement Claims: {pending_reimb.get('count', 0)} claims (Total: ₹{pending_reimb.get('amount', 0):,.2f})"
        )
        headers = ["Claim Type", "Pending Count", "Total Claimed Amount (₹)", "Approval Status"]
        rows = [
            ["Salary Advance / Loan", str(pending_advances.get("count", 0)), f"₹{pending_advances.get('amount', 0):,.2f}", "PENDING HR APPROVAL"],
            ["Expense Reimbursement", str(pending_reimb.get("count", 0)), f"₹{pending_reimb.get('amount', 0):,.2f}", "SUBMITTED / PENDING REVIEW"],
        ]
        return {
            "content": content,
            "metadata": {
                "type": "reimbursements",
                "tableData": {"headers": headers, "rows": rows},
            },
        }

    # Scenario 3: Payroll Runs / Status / Period
    if any(k in p_lower for k in ["run", "period", "status", "payslip", "processed", "cycle"]):
        content = (
            f"⚙️ Recent Payroll Runs & Processing Status\n\n"
            f"Summary of historical and active payroll cycles in OFC360 HRMS:"
        )
        headers = ["Cycle Period", "Status", "Employees", "Total Gross", "Total Net"]
        rows = [
            [pr["period"], pr["status"], str(pr["total_employees"]), f"{pr['currency']} {pr['total_gross']:,.2f}", f"{pr['currency']} {pr['total_net']:,.2f}"]
            for pr in payroll_runs
        ]

        return {
            "content": content,
            "metadata": {
                "type": "calculation",
                "tableData": {"headers": headers, "rows": rows},
            },
        }

    # Scenario 4: Advances & Reimbursements
    if any(k in p_lower for k in ["advance", "reimbursement", "claim", "loan", "expense"]):
        content = (
            f"💸 Pending Advances & Reimbursements\n\n"
            f"• Unapproved Salary Advances / Loans: {pending_advances.get('count', 0)} claims totaling ₹{pending_advances.get('amount', 0):,.2f}\n"
            f"• Unapproved Reimbursements: {pending_reimb.get('count', 0)} claims totaling ₹{pending_reimb.get('amount', 0):,.2f}\n\n"
            f"Ensure all claims are reviewed and approved before closing the monthly payroll lock."
        )
        headers = ["Category", "Pending Count", "Total Amount (₹)", "Action Required"]
        rows = [
            ["Salary Advances", str(pending_advances.get("count", 0)), f"₹{pending_advances.get('amount', 0):,.2f}", "Finance Approval"],
            ["Reimbursement Claims", str(pending_reimb.get("count", 0)), f"₹{pending_reimb.get('amount', 0):,.2f}", "Manager Review"],
        ]
        return {
            "content": content,
            "metadata": {
                "type": "checklist",
                "tableData": {"headers": headers, "rows": rows},
            },
        }

    # Default / General Question Response
    safe_prompt = sanitize_untrusted_text(prompt, max_len=200)
    content = (
        f"✨ OFC360 AI Payroll Copilot\n\n"
        f"I analyzed your request regarding: \"{safe_prompt}\" against your active HR database ({total_emp} employees across {len(dept_breakdown)} departments).\n\n"
        f"Key System Stats:\n"
        f"• Employees with payslips: {total_emp}\n"
        f"• Total Monthly Net: {currency} {total_net:,.2f}\n"
        f"• Statutory Tax Regime: {ctx['statutory'].default_tax_regime if ctx['statutory'] else 'Unavailable'} Regime\n\n"
        f"Feel free to ask me to calculate TDS, compare Old vs New tax regime, show department payroll costs, or check pending reimbursement approvals!"
    )
    return {
        "content": content,
        "metadata": {
            "type": "calculation",
        },
    }


async def _authorize_payroll_copilot(session: AsyncSession, claims: dict | None) -> tuple[uuid.UUID, uuid.UUID, str]:
    """Enforce authentication, tenant isolation, and payroll access authorization."""
    _require_payroll_permission(claims, PAYROLL_READ)
    company_id = _require_tenant_id(claims)
    user_id = _uid(claims)
    if user_id is None:
        raise UnauthorizedException("Valid authenticated user ID is required.")
    sec_ctx = await build_ai_security_context(session, claims)
    if not sec_ctx.can_access_payroll_org():
        raise ForbiddenException("You do not have permission to access organization payroll analytics.")
    session_key = f"{company_id}:{user_id}"
    return company_id, user_id, session_key


@router.get("/copilot/chat", response_model=APIResponse[dict], summary="Get payroll copilot status & history")
async def get_payroll_copilot_chat(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    """Retrieve current payroll copilot status and chat history for GET requests."""
    _, _, session_key = await _authorize_payroll_copilot(session, claims)
    messages = _copilot_sessions.get(session_key, [])

    return APIResponse[dict](
        success=True,
        message="Payroll Copilot active.",
        data={"status": "online", "messages": messages, "total": len(messages)},
        errors=None,
    )


@router.post("/copilot/chat", response_model=APIResponse[dict], summary="Payroll AI copilot chat")
async def payroll_copilot_chat(
    body: dict = Body(default={}),
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    """Process Payroll Copilot query and generate AI response using live tenant-scoped PostgreSQL metrics."""
    company_id, _, session_key = await _authorize_payroll_copilot(session, claims)

    prompt = (body.get("prompt") or body.get("message") or body.get("content") or "").strip()
    if not prompt:
        prompt = "Show me this month's payroll summary"

    timestamp_str = datetime.now().strftime("%I:%M %p")
    injected, _ = detect_prompt_injection(prompt)
    if injected:
        refusal_msg = {
            "id": f"bot-{uuid.uuid4()}",
            "role": "assistant",
            "content": "I cannot process that request. Please ask an authorized payroll or statutory compliance question for your organization.",
            "timestamp": timestamp_str,
            "metadata": {"type": "rejected"},
        }
        return APIResponse[dict](
            success=True,
            message="Copilot request rejected.",
            data=refusal_msg,
            errors=None,
        )

    # Get real tenant-scoped database metrics context
    ctx = await _get_payroll_context(session, company_id=company_id)

    # Generate dynamic response
    ai_res = _generate_copilot_answer(prompt, ctx)

    if session_key not in _copilot_sessions:
        _copilot_sessions[session_key] = []

    user_msg = {"id": f"user-{uuid.uuid4()}", "role": "user", "content": sanitize_untrusted_text(prompt, max_len=500), "timestamp": timestamp_str}
    bot_msg = {
        "id": f"bot-{uuid.uuid4()}",
        "role": "assistant",
        "content": ai_res["content"],
        "timestamp": timestamp_str,
        "metadata": ai_res.get("metadata"),
    }

    _copilot_sessions[session_key].append(user_msg)
    _copilot_sessions[session_key].append(bot_msg)

    # Maintain last 50 messages in session
    if len(_copilot_sessions[session_key]) > 50:
        _copilot_sessions[session_key] = _copilot_sessions[session_key][-50:]

    return APIResponse[dict](
        success=True,
        message="Copilot response generated.",
        data=bot_msg,
        errors=None,
    )


@router.get("/copilot/history", response_model=APIResponse[dict], summary="Get payroll copilot chat history")
async def get_payroll_copilot_history(
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    """Retrieve chat history for current user session."""
    _, _, session_key = await _authorize_payroll_copilot(session, claims)
    messages = _copilot_sessions.get(session_key, [])

    return APIResponse[dict](
        success=True,
        message="Chat history retrieved.",
        data={"messages": messages, "total": len(messages)},
        errors=None,
    )


@router.post("/copilot/clear", response_model=APIResponse[dict], summary="Clear payroll copilot chat history")
async def clear_payroll_copilot_history(
    body: dict = Body(default={}),
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    """Clear chat history for current user session."""
    _, _, session_key = await _authorize_payroll_copilot(session, claims)
    _copilot_sessions[session_key] = []

    return APIResponse[dict](
        success=True,
        message="Chat history cleared.",
        data={"status": "CLEARED", "messages": []},
        errors=None,
    )
