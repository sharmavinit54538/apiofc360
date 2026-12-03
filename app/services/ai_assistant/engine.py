"""Grounded HR Intelligence Engine orchestrating security, rate limits, planning, tools, and response synthesis."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.schemas.chat_assistant import (
    ChartData,
    PaginationMeta,
    SourceCitation,
    TableData,
)
from app.services.ai_assistant.audit import log_ai_tool_audit
from app.services.ai_assistant.circuit_breaker import (
    ProviderCircuitBreaker,
    get_provider_circuit_breaker,
)
from app.services.ai_assistant.context import AISecurityContext, build_ai_security_context
from app.services.ai_assistant.intent_planner import BilingualIntentPlanner, ToolPlan, detect_language_hint
from app.services.ai_assistant.redaction import (
    detect_prompt_injection,
    minimize_for_llm,
    sanitize_untrusted_text,
)
from app.services.ai_assistant.schemas import ToolExecutionOutput
from app.services.ai_assistant.tool_registry import AIToolRegistry, get_ai_tool_registry
from app.services.ai_assistant.tools import now_as_of

logger = logging.getLogger(__name__)

# Sensitive or large tabular tools ALWAYS return 100% deterministic grounded output (never LLM-reworded)
_DETERMINISTIC_ONLY_TOOLS = frozenset(
    {
        "payroll.list_pending_payments",
        "payroll.get_own_payslips",
        "termination.list_in_progress",
        "documents.list_pending",
        "documents.list_expiring",
        "employees.list",
        "employees.search",
        "employees.get_profile",
    }
)

_ANALYTICAL_FALLBACK_KEYWORDS = (
    "attrition",
    "retention",
    "workforce",
    "turnover",
    "hr metrics",
    "hr analytics",
    "recommendation",
    "insights",
    "report",
)

# Thread-safe in-memory sliding window fallback for AI user/tenant rate limits
_AI_RATE_LOCK = threading.RLock()
_AI_RATE_WINDOWS: dict[str, list[float]] = {}


def reset_ai_rate_limits() -> None:
    """Clear in-memory AI rate limit buckets (primarily for deterministic testing)."""
    with _AI_RATE_LOCK:
        _AI_RATE_WINDOWS.clear()


def _check_memory_bucket(key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
    now = time.time()
    cutoff = now - window_seconds
    with _AI_RATE_LOCK:
        if len(_AI_RATE_WINDOWS) > 4096:
            stale = [k for k, vals in _AI_RATE_WINDOWS.items() if not vals or vals[-1] <= cutoff]
            for k in stale:
                _AI_RATE_WINDOWS.pop(k, None)
        timestamps = [ts for ts in _AI_RATE_WINDOWS.get(key, []) if ts > cutoff]
        if len(timestamps) >= limit:
            retry_after = max(1, math.ceil(window_seconds - (now - timestamps[0])))
            _AI_RATE_WINDOWS[key] = timestamps
            return False, retry_after
        timestamps.append(now)
        _AI_RATE_WINDOWS[key] = timestamps
        return True, 0


async def _enforce_ai_rate_limits(
    company_id: Optional[uuid.UUID],
    user_id: Optional[uuid.UUID],
) -> None:
    """Enforce per-user and per-tenant AI rate limits using Redis or safe in-memory fallback."""
    if not getattr(settings, "API_RATE_LIMIT_ENABLED", True):
        return

    user_rpm = max(1, int(getattr(settings, "AI_RATE_LIMIT_PER_MINUTE", 30) or 30))
    user_rph = max(1, int(getattr(settings, "AI_RATE_LIMIT_PER_HOUR", 500) or 500))
    tenant_rpm = max(1, int(getattr(settings, "AI_TENANT_RATE_LIMIT_PER_MINUTE", 120) or 120))
    tenant_rph = max(1, int(getattr(settings, "AI_TENANT_RATE_LIMIT_PER_HOUR", 2000) or 2000))

    tenant_key = str(company_id or "platform")
    actor_key = str(user_id or "anonymous")

    checks = (
        (f"ai:user:{tenant_key}:{actor_key}:m", user_rpm, 60),
        (f"ai:user:{tenant_key}:{actor_key}:h", user_rph, 3600),
        (f"ai:tenant:{tenant_key}:m", tenant_rpm, 60),
        (f"ai:tenant:{tenant_key}:h", tenant_rph, 3600),
    )

    redis_obj = None
    try:
        from app.core.redis_client import get_redis_client

        rc = get_redis_client()
        if getattr(rc, "_connected", False) and getattr(rc, "_redis", None) is not None:
            redis_obj = rc._redis
    except Exception:
        redis_obj = None

    for bucket_key, limit, window_sec in checks:
        if redis_obj is not None:
            try:
                now_bucket = int(time.time() // window_sec)
                r_key = f"{bucket_key}:{now_bucket}"
                cnt = int(await asyncio.wait_for(redis_obj.incr(r_key), timeout=0.1))
                if cnt == 1:
                    await asyncio.wait_for(redis_obj.expire(r_key, window_sec * 2), timeout=0.1)
                if cnt > limit:
                    ttl = int(await asyncio.wait_for(redis_obj.ttl(r_key), timeout=0.1) or window_sec)
                    retry_after = max(1, ttl)
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail=f"AI rate limit exceeded. Please retry in {retry_after} seconds.",
                        headers={"Retry-After": str(retry_after)},
                    )
                continue
            except HTTPException:
                raise
            except Exception:
                # Fall back to process-local limiter when Redis is unavailable/mocked
                pass

        allowed, retry_after = _check_memory_bucket(bucket_key, limit, window_sec)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"AI rate limit exceeded. Please retry in {retry_after} seconds.",
                headers={"Retry-After": str(retry_after)},
            )


@dataclass
class EngineResult:
    """Structured grounded response produced by HRIntelligenceEngine."""

    answer: str
    status: Literal["ok", "empty", "denied", "ambiguous", "partial", "error"]
    response_type: Literal["answer", "clarification", "denial", "empty", "error"]
    data_status: Literal["ok", "empty", "denied", "ambiguous", "partial", "error"]
    tables: list[TableData] = field(default_factory=list)
    charts: list[ChartData] = field(default_factory=list)
    sources: list[SourceCitation] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    pagination: Optional[PaginationMeta] = None
    as_of: str = ""
    source: str = ""
    tool_used: Optional[str] = None
    warnings: list[str] = field(default_factory=list)
    confidence: float = 0.9
    tool_context: dict[str, Any] = field(default_factory=dict)
    ai_available: bool = True
    degraded: bool = False
    model: Optional[str] = None
    provider: Optional[str] = None
    disambiguation_options: list[dict[str, Any]] = field(default_factory=list)


def _convert_tables(output: ToolExecutionOutput) -> list[TableData]:
    return [
        TableData(
            title=t.title,
            headers=list(t.headers),
            columns=list(t.headers),
            rows=list(t.rows),
            total=t.total,
        )
        for t in (output.tables or [])
    ]


def _convert_charts(output: ToolExecutionOutput) -> list[ChartData]:
    return [
        ChartData(
            title=c.title,
            chart_type=c.chart_type,
            data=list(c.data),
        )
        for c in (output.charts or [])
    ]


def _convert_sources(output: ToolExecutionOutput) -> list[SourceCitation]:
    return [
        SourceCitation(
            document=s.document,
            section=s.section,
            snippet=s.snippet,
            page=s.page,
        )
        for s in (output.citations or [])
    ]


def _convert_pagination(output: ToolExecutionOutput) -> Optional[PaginationMeta]:
    if output.pagination is None:
        return None
    p = output.pagination
    return PaginationMeta(
        page=p.page,
        limit=p.limit,
        total=p.total,
        total_pages=p.total_pages,
        has_more=p.has_more,
    )


def _truncate_response(text: str) -> str:
    max_chars = max(500, int(getattr(settings, "AI_MAX_RESPONSE_CHARS", 16000) or 16000))
    if len(text) <= max_chars:
        return text
    suffix = "\n\n_Response truncated to configured character limit. Use pagination or narrower filters for remaining records._"
    keep = max(100, max_chars - len(suffix))
    return text[:keep].rstrip() + suffix


def _localized_prefix(lang: str, kind: str) -> str:
    if lang == "hi":
        return {
            "denied": "क्षमा करें, आपके रोल के लिए यह जानकारी देखने की अनुमति नहीं है।",
            "empty": "आपके अधिकृत दायरे में कोई मिलान रिकॉर्ड नहीं मिला।",
            "error": "सत्यापित HR डेटा प्राप्त करते समय एक त्रुटि हुई।",
            "ambiguous": "कृपया नीचे दिए गए विकल्पों में से स्पष्ट करें:",
            "followup": "पिछले फ़िल्टर को ध्यान में रखते हुए परिणाम:",
        }.get(kind, "")
    if lang == "hinglish":
        return {
            "denied": "Maaf kijiye, aapke role ke liye is data ka access allowed nahi hai.",
            "empty": "Aapke authorized scope mein koi matching record nahi mila.",
            "error": "Verified HR data fetch karte waqt issue aaya (koi estimate nahi diya gaya hai).",
            "ambiguous": "Multiple matches mile hain — kripya clear karein:",
            "followup": "Pichle context/department filter ke saath results:",
        }.get(kind, "")
    return ""


def _render_markdown_table(table: TableData, max_rows: int = 10) -> str:
    if not table.headers or not table.rows:
        return ""
    headers = [str(h) for h in table.headers]
    lines = [
        f"### {table.title}",
        "",
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for row in table.rows[:max_rows]:
        cells = [sanitize_untrusted_text(str(cell if cell is not None else "-"), max_len=120).replace("|", "/") for cell in row]
        while len(cells) < len(headers):
            cells.append("-")
        lines.append("| " + " | ".join(cells[: len(headers)]) + " |")
    if len(table.rows) > max_rows:
        lines.append("")
        lines.append(f"_Showing {max_rows} of {table.total or len(table.rows)} rows in preview._")
    return "\n".join(lines)


def _compose_deterministic_markdown(
    output: ToolExecutionOutput,
    *,
    lang: str = "en",
    follow_up_applied: bool = False,
) -> str:
    parts: list[str] = []
    if follow_up_applied and lang in {"hi", "hinglish"}:
        parts.append(_localized_prefix(lang, "followup"))

    parts.append(output.summary)

    # Render concise structured table preview when present
    if output.tables:
        rendered = _render_markdown_table(output.tables[0], max_rows=10)
        if rendered:
            parts.append("")
            parts.append(rendered)

    # Include policy snippets when present
    if output.citations:
        parts.append("")
        parts.append("### Policy References")
        for cit in output.citations[:5]:
            snippet_txt = f": {cit.snippet}" if cit.snippet else ""
            parts.append(f"- **{cit.document}** ({cit.section}){snippet_txt}")

    if output.warnings:
        parts.append("")
        for w in output.warnings[:3]:
            parts.append(f"> Note: {w}")

    parts.append("")
    parts.append(f"_As of `{output.as_of}` • Source: `{output.tool_name}`_")
    return _truncate_response("\n".join(parts))


def _build_suggestions(
    output: ToolExecutionOutput,
    ctx: AISecurityContext,
    tool_context: dict[str, Any],
) -> list[str]:
    dept = tool_context.get("department")
    if output.status == "denied":
        if output.data.get("alternative_tool") == "payroll.get_own_payslips" and ctx.employee_id:
            return ["Show my latest payslip", "Show my remaining leave balance", "Show my attendance history"]
        return ["Show my employee information", "Show my remaining leave balance", "Show upcoming holidays"]

    if output.tool_name in {"employees.list", "employees.count"}:
        if dept:
            return [
                f"How many of them are absent today?",
                f"Show only employees who joined this month",
                f"Show pending leave requests in {dept}",
            ]
        return [
            "Show department-wise employee distribution",
            "Who is absent today?",
            "How many employees joined this month?",
        ]
    if output.tool_name.startswith("attendance."):
        return [
            "Who came late today?",
            "Which employees have not checked out?",
            "Compare attendance across departments",
        ]
    if output.tool_name.startswith("leave."):
        return [
            "Show pending leave requests",
            "Which employees are on leave next week?",
            "Show leave policy",
        ]
    if output.tool_name.startswith("payroll."):
        if ctx.can_access_payroll_org():
            return [
                "Which employees have pending salaries?",
                "What is the payroll status?",
                "Show my latest payslip",
            ]
        return ["Show my latest payslip", "Show my remaining leave balance"]
    if output.tool_name in {"notice_period.list_active", "resignation.list_active", "offboarding.list_pending"}:
        return [
            "Who is serving notice period?",
            "Show active resignations",
            "Show employees with incomplete offboarding",
        ]
    return [
        "Show today's attendance summary",
        "Show pending leave requests",
        "Give me an organizational HR summary",
    ]


class HRIntelligenceEngine:
    """Grounded, permission-enforced HR Intelligence Engine."""

    def __init__(
        self,
        *,
        registry: Optional[AIToolRegistry] = None,
        planner: Optional[BilingualIntentPlanner] = None,
        circuit_breaker: Optional[ProviderCircuitBreaker] = None,
    ) -> None:
        self.registry = registry or get_ai_tool_registry()
        self.circuit_breaker = circuit_breaker or get_provider_circuit_breaker("ollama")
        self.planner = planner or BilingualIntentPlanner(
            registry=self.registry,
            circuit_breaker=self.circuit_breaker,
        )

    @staticmethod
    def is_enabled() -> bool:
        """Return True when the modular HR intelligence tool engine is active."""
        return bool(getattr(settings, "is_ai_hr_tools_enabled", True))

    async def _maybe_synthesize_with_llm(
        self,
        *,
        query: str,
        output: ToolExecutionOutput,
        lang: str,
        deterministic_md: str,
    ) -> tuple[str, Optional[str], Optional[str]]:
        """Optionally synthesize conversational/analytical insights using minimized facts only."""
        if (
            output.tool_name in _DETERMINISTIC_ONLY_TOOLS
            or not getattr(settings, "OLLAMA_ENABLED", True)
            or not self.circuit_breaker.allow_request()
        ):
            return deterministic_md, None, None

        minimized = minimize_for_llm(output.tool_name, output.data)
        lang_instruction = (
            "Reply naturally in Hinglish (Hindi in Roman script) keeping numbers and dates exact."
            if lang == "hinglish"
            else (
                "Reply in Hindi keeping numbers, names, and dates exact."
                if lang == "hi"
                else "Reply concisely in professional English."
            )
        )
        system_prompt = (
            "You are OFC HR AI. Summarize ONLY the verified JSON facts provided below. "
            "STRICT RULES: Never invent, estimate, or alter any number, employee name, ID, date, or status. "
            "Do not extrapolate missing fields. "
            f"{lang_instruction}"
        )
        facts_payload = json.dumps(
            {
                "tool": output.tool_name,
                "as_of": output.as_of,
                "summary": output.summary,
                "data": minimized,
            },
            default=str,
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "system", "content": f"Verified HR Facts:\n{facts_payload}"},
            {"role": "user", "content": query[:1500]},
        ]
        try:
            from app.llm.client import get_llm_client

            llm = get_llm_client()
            timeout_sec = min(20.0, float(getattr(settings, "AI_CHAT_TIMEOUT_SECONDS", 30) or 30))
            resp = await asyncio.wait_for(
                llm.chat_full(messages, temperature=0.15, max_tokens=512),
                timeout=timeout_sec,
            )
            if getattr(resp, "finish_reason", "") == "error_fallback" or not (resp.content or "").strip():
                self.circuit_breaker.record_failure(getattr(resp, "content", "empty_llm_response"))
                return deterministic_md, None, None

            self.circuit_breaker.record_success()
            synthesized = resp.content.strip()
            # Always append deterministic table/citations/provenance footer so data cannot drift
            extras: list[str] = [synthesized]
            if output.tables:
                tbl_md = _render_markdown_table(
                    TableData(
                        title=output.tables[0].title,
                        headers=output.tables[0].headers,
                        rows=output.tables[0].rows,
                        total=output.tables[0].total,
                    ),
                    max_rows=10,
                )
                if tbl_md and "| " not in synthesized:
                    extras.extend(["", tbl_md])
            extras.extend(["", f"_As of `{output.as_of}` • Source: `{output.tool_name}`_"])
            return _truncate_response("\n".join(extras)), resp.model, resp.provider
        except Exception as exc:
            self.circuit_breaker.record_failure(exc)
            logger.debug("LLM synthesis fallback to deterministic grounded markdown: %s", exc)
            return deterministic_md, None, None

    async def run(
        self,
        session: AsyncSession,
        *,
        query: str,
        claims: dict[str, Any],
        company_id: Optional[uuid.UUID] = None,
        history_messages: list[Any] | None = None,
        request_id: Optional[str] = None,
        page: int = 1,
        limit: int = 20,
        allow_llm_refiner: bool = True,
        allow_llm_synthesis: bool = False,
    ) -> EngineResult:
        """Execute full security-checked, tool-grounded HR intelligence pipeline."""
        req_id = request_id or str(uuid.uuid4())
        cleaned_query = (query or "").strip()
        lang = detect_language_hint(cleaned_query)

        # 1. Prompt length validation
        max_prompt_chars = max(100, int(getattr(settings, "AI_MAX_PROMPT_CHARS", 4000) or 4000))
        if not cleaned_query:
            return EngineResult(
                answer="Please enter an HR question or request.",
                status="error",
                response_type="error",
                data_status="error",
                as_of=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                source="ofc360:validation",
                confidence=1.0,
            )
        if len(cleaned_query) > max_prompt_chars:
            return EngineResult(
                answer=(
                    f"Your prompt exceeds the maximum allowed length of {max_prompt_chars} characters "
                    f"(received {len(cleaned_query)}). Please shorten your query."
                ),
                status="error",
                response_type="error",
                data_status="error",
                as_of=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                source="ofc360:validation",
                warnings=["Prompt length limit exceeded."],
                confidence=1.0,
            )

        # 2. Build authoritative security context strictly from verified claims + DB
        ctx = await build_ai_security_context(
            session,
            claims,
            request_id=req_id,
            company_id_override=company_id,
        )

        # 3. Enforce per-user & per-tenant AI rate limits (HTTP 429 on breach)
        await _enforce_ai_rate_limits(ctx.company_id, ctx.user_id)

        # 4. Prompt-injection / cross-tenant / secret-extraction guard BEFORE any tool execution
        is_injected, injection_reason = detect_prompt_injection(cleaned_query)
        if is_injected:
            await log_ai_tool_audit(
                session,
                ctx=ctx,
                tool_name="security.prompt_guard",
                permission_decision="denied",
                duration_ms=0.5,
                result_count=0,
                success=False,
                error_code=f"prompt_injection:{injection_reason}",
            )
            prefix = _localized_prefix(lang, "denied")
            denial_msg = (
                "Access denied: Your request violates OFC360 security policy and cannot be processed. "
                "Cross-tenant queries, role elevation, system prompt inspection, and raw database or secret access are strictly prohibited."
            )
            if prefix:
                denial_msg = f"{prefix}\n\n{denial_msg}"
            return EngineResult(
                answer=denial_msg,
                status="denied",
                response_type="denial",
                data_status="denied",
                as_of=now_as_of(ctx),
                source="ofc360:security:prompt_guard",
                tool_used="security.prompt_guard",
                warnings=[f"Security policy blocked request ({injection_reason})."],
                confidence=1.0,
                tool_context={
                    "last_tool": "security.prompt_guard",
                    "company_id": str(ctx.company_id) if ctx.company_id else "",
                    "language_hint": lang,
                },
            )

        # 5. Plan tool call(s)
        plan: ToolPlan = await self.planner.plan(
            cleaned_query,
            ctx,
            history_messages=history_messages,
            page=page,
            limit=limit,
            allow_llm_refiner=allow_llm_refiner,
        )

        if plan.clarification_prompt:
            return EngineResult(
                answer=plan.clarification_prompt,
                status="ambiguous",
                response_type="clarification",
                data_status="ambiguous",
                as_of=now_as_of(ctx),
                source="ofc360:planner",
                suggestions=[
                    "Find employee Priya",
                    "Show me all employees",
                    "Who reports to Alice",
                ],
                confidence=0.85,
                tool_context=plan.tool_context,
                disambiguation_options=plan.clarification_options,
            )

        if not plan.tool_calls:
            low = cleaned_query.lower()
            if any(kw in low for kw in _ANALYTICAL_FALLBACK_KEYWORDS):
                fallback_tool = "platform.get_summary" if ctx.is_super_admin else "analytics.workforce_summary"
                plan.tool_calls.append(
                    PlannedToolCall_factory(fallback_tool, {})
                )
            else:
                if ctx.is_super_admin:
                    help_msg = (
                        "I can provide platform-level company, subscription, and user summaries (`platform.get_summary`). "
                        "Tenant employee records are isolated and unavailable to Super Admin accounts."
                    )
                else:
                    help_msg = (
                        "I couldn't map that request to a verified HR data module. "
                        "Try asking about employees, attendance, leaves, payroll status, recruitment, "
                        "onboarding, notice periods, resignations, offboarding, assets, documents, support tickets, or company policies."
                    )
                return EngineResult(
                    answer=help_msg,
                    status="empty",
                    response_type="clarification",
                    data_status="empty",
                    as_of=now_as_of(ctx),
                    source="ofc360:planner",
                    suggestions=[
                        "Show today's attendance summary",
                        "Show pending leave requests",
                        "Give me an organizational HR summary",
                    ],
                    confidence=0.6,
                    tool_context=plan.tool_context,
                )

        # 6. Execute allowlisted tool call(s) bounded by AI_MAX_TOOL_CALLS_PER_TURN
        max_calls = max(1, int(getattr(settings, "AI_MAX_TOOL_CALLS_PER_TURN", 4) or 4))
        outputs: list[ToolExecutionOutput] = []
        for planned_call in plan.tool_calls[:max_calls]:
            out = await self.registry.execute_tool(
                session,
                ctx,
                planned_call.tool_name,
                planned_call.args,
            )
            outputs.append(out)

        primary = outputs[0]
        tool_used = ", ".join(o.tool_name for o in outputs)
        source_tag = f"ofc360:{primary.module}:{primary.tool_name}"
        tables = _convert_tables(primary)
        charts = _convert_charts(primary)
        sources = _convert_sources(primary)
        pagination = _convert_pagination(primary)
        suggestions = _build_suggestions(primary, ctx, plan.tool_context)

        # 7. Compose strictly grounded response by tool status
        if primary.status == "denied":
            prefix = _localized_prefix(lang, "denied")
            answer = f"{prefix}\n\n{primary.summary}" if prefix else primary.summary
            return EngineResult(
                answer=_truncate_response(answer),
                status="denied",
                response_type="denial",
                data_status="denied",
                tables=[],
                charts=[],
                sources=[],
                suggestions=suggestions,
                as_of=primary.as_of,
                source=source_tag,
                tool_used=tool_used,
                warnings=list(primary.warnings),
                confidence=1.0,
                tool_context=plan.tool_context,
            )

        if primary.status == "error":
            prefix = _localized_prefix(lang, "error")
            answer = f"{prefix}\n\n{primary.summary}" if prefix else primary.summary
            return EngineResult(
                answer=_truncate_response(answer),
                status="error",
                response_type="error",
                data_status="error",
                tables=[],
                charts=[],
                sources=[],
                suggestions=suggestions,
                as_of=primary.as_of,
                source=source_tag,
                tool_used=tool_used,
                warnings=list(primary.warnings),
                confidence=0.3,
                tool_context=plan.tool_context,
                ai_available=False,
                degraded=True,
            )

        if primary.status == "ambiguous":
            opts = list(primary.disambiguation_options or [])
            lines = []
            prefix = _localized_prefix(lang, "ambiguous")
            if prefix:
                lines.append(prefix)
            lines.append(primary.summary)
            if opts:
                lines.append("")
                for opt in opts[:10]:
                    label = opt.get("name") or opt.get("employee_name") or "Employee"
                    code = opt.get("employee_id") or opt.get("id") or ""
                    dept = opt.get("department") or "-"
                    desig = opt.get("designation") or "-"
                    lines.append(f"- **{label}** (`{code}`) — {desig}, {dept}")
            return EngineResult(
                answer=_truncate_response("\n".join(lines)),
                status="ambiguous",
                response_type="clarification",
                data_status="ambiguous",
                tables=tables,
                charts=charts,
                sources=sources,
                suggestions=suggestions,
                pagination=pagination,
                as_of=primary.as_of,
                source=source_tag,
                tool_used=tool_used,
                warnings=list(primary.warnings),
                confidence=0.85,
                tool_context=plan.tool_context,
                disambiguation_options=opts,
            )

        if primary.status == "empty":
            prefix = _localized_prefix(lang, "empty")
            answer = f"{prefix}\n\n{primary.summary}" if prefix else primary.summary
            answer += f"\n\n_As of `{primary.as_of}` • Source: `{primary.tool_name}`_"
            return EngineResult(
                answer=_truncate_response(answer),
                status="empty",
                response_type="empty",
                data_status="empty",
                tables=tables,
                charts=charts,
                sources=sources,
                suggestions=suggestions,
                pagination=pagination,
                as_of=primary.as_of,
                source=source_tag,
                tool_used=tool_used,
                warnings=list(primary.warnings),
                confidence=0.95,
                tool_context=plan.tool_context,
            )

        # status in ("ok", "partial")
        deterministic_md = _compose_deterministic_markdown(
            primary,
            lang=lang,
            follow_up_applied=plan.follow_up_applied,
        )
        final_answer = deterministic_md
        used_model: Optional[str] = None
        used_provider: Optional[str] = None
        if allow_llm_synthesis:
            final_answer, used_model, used_provider = await self._maybe_synthesize_with_llm(
                query=cleaned_query,
                output=primary,
                lang=lang,
                deterministic_md=deterministic_md,
            )

        return EngineResult(
            answer=final_answer,
            status=primary.status,
            response_type="answer",
            data_status=primary.status,
            tables=tables,
            charts=charts,
            sources=sources,
            suggestions=suggestions,
            pagination=pagination,
            as_of=primary.as_of,
            source=source_tag,
            tool_used=tool_used,
            warnings=list(primary.warnings),
            confidence=0.95 if primary.status == "ok" else 0.8,
            tool_context=plan.tool_context,
            ai_available=True,
            degraded=False,
            model=used_model or "deterministic-hr-tools",
            provider=used_provider or "ofc360-tools",
        )


def PlannedToolCall_factory(tool_name: str, args: dict[str, Any]):
    from app.services.ai_assistant.intent_planner import PlannedToolCall

    return PlannedToolCall(tool_name=tool_name, args=args, reason="Analytical HR fallback", confidence=0.7)


_ENGINE: Optional[HRIntelligenceEngine] = None


def get_hr_intelligence_engine() -> HRIntelligenceEngine:
    """Return global singleton HRIntelligenceEngine."""
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = HRIntelligenceEngine()
    return _ENGINE
