"""Centralized audit logging service for payroll lifecycle events."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Optional
from sqlalchemy.ext.asyncio import AsyncSession

from app.middleware.request_id import get_current_correlation_id, get_current_request_id
from app.models.payroll import PayrollAuditLog

logger = logging.getLogger(__name__)

_SENSITIVE_AUDIT_KEYS = (
    "account_number",
    "bank_account_number",
    "pan",
    "pan_number",
    "aadhaar",
    "aadhaar_number",
    "uan",
    "uan_number",
    "esic",
    "esic_number",
    "password",
    "token",
    "secret",
    "refresh_token",
    "access_token",
    "api_key",
)


def _mask_secret_value(val: Any, key_name: str = "") -> Any:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return s
    k_lower = key_name.lower()
    if any(tok in k_lower for tok in ("password", "token", "secret", "api_key")):
        return "***REDACTED***"
    if len(s) <= 4:
        return "****"
    return ("*" * min(8, len(s) - 4)) + s[-4:]


def sanitize_audit_data(data: Any) -> Any:
    """Recursively mask sensitive financial/PII/credential keys before persisting audit logs."""
    if isinstance(data, dict):
        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            k_str = str(k)
            k_lower = k_str.lower()
            if any(
                k_lower == sens or k_lower.endswith(f"_{sens}") or sens in ("password", "token", "secret") and sens in k_lower
                for sens in _SENSITIVE_AUDIT_KEYS
            ):
                if isinstance(v, dict) and ("old" in v or "new" in v):
                    cleaned[k_str] = {
                        sk: _mask_secret_value(sv, k_str) if sk in ("old", "new") else sanitize_audit_data(sv)
                        for sk, sv in v.items()
                    }
                else:
                    cleaned[k_str] = _mask_secret_value(v, k_str)
            else:
                cleaned[k_str] = sanitize_audit_data(v)
        return cleaned
    if isinstance(data, list):
        return [sanitize_audit_data(item) for item in data]
    return data


class PayrollAuditService:
    """Logs state transitions and sensitive data access."""

    @classmethod
    async def log_event(
        cls,
        session: AsyncSession,
        entity_type: str,
        entity_id: uuid.UUID | str | None,
        action: str,
        company_id: uuid.UUID | str | None = None,
        actor_id: uuid.UUID | str | None = None,
        actor_role: str | None = None,
        before_status: str | None = None,
        after_status: str | None = None,
        reason: str | None = None,
        extra_data: Optional[dict[str, Any]] = None,
        result: Optional[str] = None,
        correlation_id: Optional[str] = None,
    ) -> PayrollAuditLog:
        """Create and persist an audit log entry for a payroll state change."""
        parsed_entity_id = None
        if entity_id:
            try:
                parsed_entity_id = uuid.UUID(str(entity_id))
            except ValueError:
                parsed_entity_id = None

        parsed_company_id = None
        if company_id:
            try:
                parsed_company_id = uuid.UUID(str(company_id))
            except ValueError:
                parsed_company_id = None

        parsed_actor_id = None
        if actor_id:
            try:
                parsed_actor_id = uuid.UUID(str(actor_id))
            except ValueError:
                parsed_actor_id = None

        corr_id = correlation_id or get_current_correlation_id() or get_current_request_id()
        action_upper = str(action or "EVENT").upper()
        computed_result = (result or ("FAILED" if "FAIL" in action_upper or "ERROR" in action_upper else "SUCCESS")).upper()

        entry = PayrollAuditLog(
            id=uuid.uuid4(),
            entity_type=entity_type,
            entity_id=parsed_entity_id,
            company_id=parsed_company_id,
            action=action_upper,
            actor_id=parsed_actor_id,
            actor_role=actor_role,
            old_status=before_status,
            new_status=after_status,
            reason=reason,
            request_correlation_id=corr_id,
            result=computed_result,
            extra_data=sanitize_audit_data(extra_data or {}),
        )
        try:
            async with session.begin_nested():
                session.add(entry)
                await session.flush()
        except Exception as e:
            logger.warning("Failed to flush audit log entry: %s", e)
        return entry
