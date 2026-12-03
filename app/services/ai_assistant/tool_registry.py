"""Allowlisted read-only HR tool registry with strict validation, timeout, redaction, and auditing."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services.ai_assistant.audit import log_ai_tool_audit
from app.services.ai_assistant.context import AISecurityContext
from app.services.ai_assistant.redaction import redact_payload
from app.services.ai_assistant.schemas import TOOL_INPUT_SCHEMAS, ToolExecutionOutput
from app.services.ai_assistant.tools import (
    ALL_TOOLS,
    now_as_of,
    resolve_directory_scope,
    resolve_hr_scope,
)

logger = logging.getLogger(__name__)

_SECURITY_OVERRIDE_KEYS = frozenset(
    {
        "company_id",
        "tenant_id",
        "organization_id",
        "org_id",
        "role",
        "operational_role",
        "user_id",
        "is_super_admin",
        "permissions",
        "bypass_tenant",
        "team_employee_ids",
    }
)


def _is_tenant_user(ctx: AISecurityContext) -> bool:
    return not ctx.is_super_admin and ctx.company_id is not None


def _allow_directory_aggregate(ctx: AISecurityContext) -> bool:
    if not _is_tenant_user(ctx):
        return False
    scope, _ = resolve_directory_scope(ctx)
    return scope in ("org", "team")


def _allow_hr_non_self(ctx: AISecurityContext) -> bool:
    if not _is_tenant_user(ctx):
        return False
    dir_scope, _ = resolve_directory_scope(ctx)
    hr_scope, _ = resolve_hr_scope(ctx)
    return dir_scope in ("org", "team") or hr_scope in ("org", "team")


def _allow_own_payslips(ctx: AISecurityContext) -> bool:
    return _is_tenant_user(ctx) and ctx.employee_id is not None


def _allow_pending_payments(ctx: AISecurityContext) -> bool:
    return _is_tenant_user(ctx) and ctx.can_access_payroll_org() and ctx.can_access_individual_salaries()


def _allow_assets_pending_returns(ctx: AISecurityContext) -> bool:
    if not _is_tenant_user(ctx):
        return False
    role = (ctx.operational_role or "").strip().lower()
    return ctx.can_access_assets_org() or role in {"hr_admin", "executive", "manager"} or ctx.employee_id is not None


@dataclass(frozen=True)
class ToolDefinition:
    """Metadata and execution policy for one allowlisted read-only HR tool."""

    name: str
    ollama_name: str
    module: str
    description: str
    scope_type: str
    input_schema: type[BaseModel]
    handler: Callable[..., Awaitable[ToolExecutionOutput]]
    max_results: int
    access_check: Callable[[AISecurityContext], bool]


def _simplify_json_schema_node(node: Any) -> Any:
    """Normalize Pydantic v2 JSON schema for Ollama function-calling compatibility."""
    if isinstance(node, dict):
        # Collapse anyOf: [{"type": "X", ...}, {"type": "null"}] -> {"type": "X", ...}
        if "anyOf" in node and isinstance(node["anyOf"], list):
            non_null = [item for item in node["anyOf"] if isinstance(item, dict) and item.get("type") != "null"]
            if len(non_null) == 1:
                merged = dict(node)
                merged.pop("anyOf", None)
                merged.update(_simplify_json_schema_node(non_null[0]))
                return merged
        cleaned: dict[str, Any] = {}
        for k, v in node.items():
            if k in {"$defs", "title"} and isinstance(v, (dict, str)) and k == "$defs":
                continue
            cleaned[k] = _simplify_json_schema_node(v)
        return cleaned
    if isinstance(node, list):
        return [_simplify_json_schema_node(item) for item in node]
    return node


def _build_parameters_schema(schema_cls: type[BaseModel]) -> dict[str, Any]:
    raw_schema = schema_cls.model_json_schema()
    props = _simplify_json_schema_node(raw_schema.get("properties") or {})
    required = list(raw_schema.get("required") or [])
    params: dict[str, Any] = {
        "type": "object",
        "properties": props,
    }
    if required:
        params["required"] = required
    return params


_TOOL_SPECS: tuple[tuple[str, str, str, str, Callable[[AISecurityContext], bool]], ...] = (
    ("employees.list", "workforce", "directory_scoped", "List employees in caller's authorized scope with filters (department, status, employment_type, manager_name, joined_from, joined_to, search).", _is_tenant_user),
    ("employees.search", "workforce", "directory_scoped", "Search employees by name, employee ID, work email, department, or designation.", _is_tenant_user),
    ("employees.get_profile", "workforce", "directory_scoped", "Get safe employee profile details for self or authorized employee.", _is_tenant_user),
    ("employees.count", "workforce", "org_or_team", "Get exact employee headcount and breakdowns by status and employment type.", _allow_directory_aggregate),
    ("departments.list", "workforce", "tenant", "List company departments with employee counts and manager names.", _is_tenant_user),
    ("departments.distribution", "workforce", "org_or_team", "Get department headcount distribution or direct reports under a manager.", _allow_directory_aggregate),
    ("designations.list", "workforce", "tenant", "List company designations with active employee counts.", _is_tenant_user),
    ("recruitment.list_jobs", "recruitment", "restricted", "List job postings and openings with application counts.", lambda ctx: _is_tenant_user(ctx) and ctx.can_access_recruitment()),
    ("recruitment.pipeline_summary", "recruitment", "restricted", "Summarize recruitment pipeline stages, interviews, requisitions, and offers.", lambda ctx: _is_tenant_user(ctx) and ctx.can_access_recruitment()),
    ("onboarding.list_pending", "onboarding", "directory_scoped", "List pending onboarding tasks/steps and upcoming joiners.", _is_tenant_user),
    ("onboarding.joining_summary", "onboarding", "org_or_team", "Summarize employees who joined in a date range plus upcoming joiners.", _allow_directory_aggregate),
    ("attendance.daily_summary", "attendance", "hr_scoped", "Get daily attendance summary (present, absent, late, on leave, WFH, holiday/off).", _is_tenant_user),
    ("attendance.list_absent", "attendance", "hr_scoped", "List scheduled employees absent on target date excluding approved leave and holidays.", _is_tenant_user),
    ("attendance.list_late", "attendance", "hr_scoped", "List late arrivals and/or employees missing check-out on target date.", _is_tenant_user),
    ("attendance.employee_history", "attendance", "hr_scoped", "Get attendance history over a date range or department-wise attendance comparison.", _is_tenant_user),
    ("leave.list_pending", "leave", "hr_scoped", "List pending leave requests in authorized scope.", _is_tenant_user),
    ("leave.list_current", "leave", "hr_scoped", "List approved/filtered leaves overlapping a date range (today, next week, month).", _is_tenant_user),
    ("leave.get_balance", "leave", "hr_scoped", "Get leave balances and comp-off availability for self or authorized team member.", _is_tenant_user),
    ("payroll.get_run_status", "payroll", "restricted", "Get organization payroll cycle, run status, disbursement counts, and totals.", lambda ctx: _is_tenant_user(ctx) and ctx.can_access_payroll_org()),
    ("payroll.list_pending_payments", "payroll", "restricted", "List employees with pending, unpaid, held, or failed salary payments.", _allow_pending_payments),
    ("payroll.get_own_payslips", "payroll", "self", "Retrieve the caller's own payslips.", _allow_own_payslips),
    ("performance.list_pending_reviews", "performance", "hr_scoped", "List pending/completed performance reviews, goals, and training assignments.", _is_tenant_user),
    ("assets.list_assigned", "assets", "hr_scoped", "List assigned company assets and department asset allocation.", _is_tenant_user),
    ("assets.list_pending_returns", "assets", "hr_scoped", "List pending asset returns for exiting or notice-period employees.", _allow_assets_pending_returns),
    ("documents.list_pending", "documents", "hr_scoped", "List pending document verifications and missing document summaries (metadata only).", _is_tenant_user),
    ("documents.list_expiring", "documents", "hr_scoped", "List documents expiring or expired within N days (metadata only).", _is_tenant_user),
    ("resignation.list_active", "exit", "hr_scoped", "List active employee resignations separated by approval stage.", _is_tenant_user),
    ("notice_period.list_active", "exit", "hr_scoped", "List employees currently serving notice period with days remaining.", _is_tenant_user),
    ("termination.list_in_progress", "exit", "restricted", "List involuntary exits (terminations, layoffs, probation failures).", lambda ctx: _is_tenant_user(ctx) and ctx.can_access_terminations()),
    ("offboarding.list_pending", "exit", "hr_scoped", "List pending offboarding workflows (KT, asset returns, clearances, interview, FnF).", _is_tenant_user),
    ("support.list_tickets", "support", "hr_scoped", "List helpdesk support tickets with SLA breach status.", lambda ctx: _is_tenant_user(ctx) and ctx.can_access_tickets_scope() != "none"),
    ("organization.get_settings", "organization", "tenant", "Get company settings, working days, shifts, upcoming holidays, and published HR policies.", lambda ctx: _is_tenant_user(ctx) and ctx.can_access_org_settings()),
    ("analytics.workforce_summary", "analytics", "org_or_team", "Get organizational HR operational snapshot across workforce, attendance, leaves, exits, jobs, and support.", _allow_hr_non_self),
    ("platform.get_summary", "platform", "platform", "Get aggregate SaaS platform company, subscription, and user counts (Super Admin only).", lambda ctx: bool(ctx.is_super_admin)),
)


class AIToolRegistry:
    """Allowlisted registry governing schema export, validation, timeout, redaction, and audit."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        self._aliases: dict[str, str] = {}
        max_results = max(1, int(getattr(settings, "AI_MAX_RESULTS_PER_TOOL", 50) or 50))

        for name, module, scope_type, description, access_check in _TOOL_SPECS:
            if name not in ALL_TOOLS or name not in TOOL_INPUT_SCHEMAS:
                raise KeyError(f"Tool '{name}' missing from ALL_TOOLS or TOOL_INPUT_SCHEMAS")
            ollama_name = name.replace(".", "_")
            defn = ToolDefinition(
                name=name,
                ollama_name=ollama_name,
                module=module,
                description=description,
                scope_type=scope_type,
                input_schema=TOOL_INPUT_SCHEMAS[name],
                handler=ALL_TOOLS[name],
                max_results=max_results,
                access_check=access_check,
            )
            self._tools[name] = defn
            self._aliases[name] = name
            self._aliases[name.lower()] = name
            self._aliases[ollama_name] = name
            self._aliases[ollama_name.lower()] = name

        # Guard against future drift if Wave 1 adds tools not yet registered here
        missing = set(ALL_TOOLS.keys()) - set(self._tools.keys())
        if missing:
            raise RuntimeError(f"Unregistered AI tools detected: {sorted(missing)}")

    def resolve_tool(self, tool_name: str) -> Optional[ToolDefinition]:
        """Resolve canonical dotted name or Ollama underscore alias."""
        if not tool_name or not isinstance(tool_name, str):
            return None
        key = tool_name.strip()
        canonical = self._aliases.get(key) or self._aliases.get(key.lower())
        return self._tools.get(canonical) if canonical else None

    def list_tools(self, ctx: Optional[AISecurityContext] = None) -> list[ToolDefinition]:
        """Return registered tools, optionally filtered to those allowed for `ctx`."""
        tools = list(self._tools.values())
        if ctx is None:
            return tools
        return [t for t in tools if t.access_check(ctx)]

    def get_ollama_tools_schema(self, ctx: AISecurityContext) -> list[dict[str, Any]]:
        """Export OpenAI/Ollama tool schemas strictly filtered to tools authorized for `ctx`."""
        exported: list[dict[str, Any]] = []
        for tool_def in self.list_tools(ctx):
            exported.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool_def.ollama_name,
                        "description": tool_def.description,
                        "parameters": _build_parameters_schema(tool_def.input_schema),
                    },
                }
            )
        return exported

    async def execute_tool(
        self,
        session: AsyncSession,
        ctx: AISecurityContext,
        tool_name: str,
        raw_args: dict[str, Any] | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> ToolExecutionOutput:
        """Validate, timeout-guard, execute, redact, and audit a single allowlisted tool call."""
        started = time.perf_counter()
        tool_def = self.resolve_tool(tool_name)

        if tool_def is None:
            duration_ms = (time.perf_counter() - started) * 1000
            await log_ai_tool_audit(
                session,
                ctx=ctx,
                tool_name=str(tool_name)[:64],
                permission_decision="denied",
                duration_ms=duration_ms,
                result_count=0,
                success=False,
                error_code="unknown_tool",
            )
            return ToolExecutionOutput(
                status="error",
                module="registry",
                tool_name=str(tool_name),
                as_of=now_as_of(ctx),
                summary=f"Requested tool '{tool_name}' is not in the allowlisted HR tool registry.",
                data={"error_code": "unknown_tool"},
                result_count=0,
            )

        args_dict: dict[str, Any]
        if raw_args is None:
            args_dict = {}
        elif isinstance(raw_args, dict):
            args_dict = dict(raw_args)
        else:
            duration_ms = (time.perf_counter() - started) * 1000
            await log_ai_tool_audit(
                session,
                ctx=ctx,
                tool_name=tool_def.name,
                permission_decision="denied",
                duration_ms=duration_ms,
                result_count=0,
                success=False,
                error_code="invalid_parameters",
            )
            return ToolExecutionOutput(
                status="error",
                module=tool_def.module,
                tool_name=tool_def.name,
                as_of=now_as_of(ctx),
                summary="Tool parameters must be a JSON object.",
                data={"error_code": "invalid_parameters"},
                result_count=0,
            )

        # Reject security/tenant override attempts explicitly before or during schema validation
        attempted_overrides = {
            str(k).strip().lower()
            for k in args_dict.keys()
            if str(k).strip().lower() in _SECURITY_OVERRIDE_KEYS
        }
        try:
            validated = tool_def.input_schema.model_validate(args_dict)
        except ValidationError as exc:
            duration_ms = (time.perf_counter() - started) * 1000
            decision = "denied" if attempted_overrides else "allowed"
            err_code = "security_override_rejected" if attempted_overrides else "invalid_parameters"
            await log_ai_tool_audit(
                session,
                ctx=ctx,
                tool_name=tool_def.name,
                permission_decision=decision,
                duration_ms=duration_ms,
                result_count=0,
                success=False,
                error_code=err_code,
                metadata={"rejected_fields": sorted(attempted_overrides)} if attempted_overrides else None,
            )
            return ToolExecutionOutput(
                status="denied" if attempted_overrides else "error",
                module=tool_def.module,
                tool_name=tool_def.name,
                as_of=now_as_of(ctx),
                summary=(
                    "Security override parameters (such as tenant or role fields) are not permitted."
                    if attempted_overrides
                    else f"Invalid parameters for {tool_def.name}: {exc.errors()[0].get('msg', 'validation failed')}."
                ),
                data={"error_code": err_code},
                result_count=0,
            )

        # Enforce global max results cap
        max_cap = max(1, min(tool_def.max_results, int(getattr(settings, "AI_MAX_RESULTS_PER_TOOL", 50) or 50)))
        if hasattr(validated, "limit") and getattr(validated, "limit", 0) > max_cap:
            validated = validated.model_copy(update={"limit": max_cap})

        effective_timeout = float(
            timeout_seconds
            if timeout_seconds is not None
            else getattr(settings, "AI_TOOL_QUERY_TIMEOUT_SECONDS", 8.0) or 8.0
        )

        try:
            output = await asyncio.wait_for(
                tool_def.handler(session, ctx, validated),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError:
            duration_ms = (time.perf_counter() - started) * 1000
            logger.warning("AI tool timeout | tool=%s | timeout=%.1fs", tool_def.name, effective_timeout)
            await log_ai_tool_audit(
                session,
                ctx=ctx,
                tool_name=tool_def.name,
                permission_decision="allowed",
                duration_ms=duration_ms,
                result_count=0,
                success=False,
                error_code="timeout",
            )
            return ToolExecutionOutput(
                status="error",
                module=tool_def.module,
                tool_name=tool_def.name,
                as_of=now_as_of(ctx),
                summary=(
                    f"The query for {tool_def.name} timed out after {effective_timeout:.1f}s. "
                    "Please narrow your filter (e.g. department or date range) and try again."
                ),
                data={"error_code": "timeout"},
                warnings=["Tool query exceeded execution timeout."],
                result_count=0,
            )
        except SQLAlchemyError as exc:
            duration_ms = (time.perf_counter() - started) * 1000
            logger.error("AI tool DB error | tool=%s | error=%s", tool_def.name, exc)
            await log_ai_tool_audit(
                session,
                ctx=ctx,
                tool_name=tool_def.name,
                permission_decision="allowed",
                duration_ms=duration_ms,
                result_count=0,
                success=False,
                error_code="db_error",
            )
            return ToolExecutionOutput(
                status="error",
                module=tool_def.module,
                tool_name=tool_def.name,
                as_of=now_as_of(ctx),
                summary="Unable to retrieve verified HR data due to a database error. No counts have been estimated.",
                data={"error_code": "db_error"},
                warnings=["Database retrieval failed."],
                result_count=0,
            )
        except Exception as exc:
            duration_ms = (time.perf_counter() - started) * 1000
            logger.error("AI tool unexpected error | tool=%s | error=%s", tool_def.name, exc)
            await log_ai_tool_audit(
                session,
                ctx=ctx,
                tool_name=tool_def.name,
                permission_decision="allowed",
                duration_ms=duration_ms,
                result_count=0,
                success=False,
                error_code="tool_error",
            )
            return ToolExecutionOutput(
                status="error",
                module=tool_def.module,
                tool_name=tool_def.name,
                as_of=now_as_of(ctx),
                summary="Unable to complete this HR data request safely. Please try again.",
                data={"error_code": "tool_error"},
                warnings=["Unexpected tool execution error."],
                result_count=0,
            )

        # Defense-in-depth redaction on output data
        allow_contact = ctx.visible_employee_scope() in {"org", "self", "team"}
        allow_salary = ctx.can_access_individual_salaries()
        if not allow_salary and not ctx.is_super_admin and ctx.employee_id is not None:
            if tool_def.name == "payroll.get_own_payslips":
                allow_salary = True
            elif tool_def.name == "employees.get_profile":
                profile_obj = (output.data or {}).get("profile")
                if isinstance(profile_obj, dict) and str(profile_obj.get("id") or "") == str(ctx.employee_id):
                    allow_salary = True

        redacted_data = redact_payload(
            output.data,
            allow_salary_fields=allow_salary,
            allow_contact_fields=allow_contact,
        )
        redacted_disambig = redact_payload(
            output.disambiguation_options,
            allow_salary_fields=False,
            allow_contact_fields=allow_contact,
        )
        cleaned_output = output.model_copy(
            update={
                "data": redacted_data if isinstance(redacted_data, dict) else {},
                "disambiguation_options": redacted_disambig if isinstance(redacted_disambig, list) else [],
            }
        )

        duration_ms = (time.perf_counter() - started) * 1000
        perm_decision = "denied" if cleaned_output.status == "denied" else "allowed"
        success_flag = cleaned_output.status in {"ok", "empty", "partial", "ambiguous"}
        err_code = None if success_flag else cleaned_output.status

        await log_ai_tool_audit(
            session,
            ctx=ctx,
            tool_name=tool_def.name,
            permission_decision=perm_decision,
            duration_ms=duration_ms,
            result_count=cleaned_output.result_count,
            success=success_flag,
            error_code=err_code,
        )
        return cleaned_output


_REGISTRY: Optional[AIToolRegistry] = None


def get_ai_tool_registry() -> AIToolRegistry:
    """Return global singleton AIToolRegistry."""
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = AIToolRegistry()
    return _REGISTRY
