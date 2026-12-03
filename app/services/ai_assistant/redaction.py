"""Security field redaction, LLM data minimization, and prompt-injection defenses."""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional
import uuid

logger = logging.getLogger(__name__)

# Keys that MUST NEVER appear in LLM context or AI API responses.
FORBIDDEN_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "password",
        "passwords",
        "password_hash",
        "hashed_password",
        "otp",
        "otp_hash",
        "access_token",
        "refresh_token",
        "id_token",
        "bearer_token",
        "jwt_token",
        "session_token",
        "token",
        "api_key",
        "secret_key",
        "field_encryption_key",
        "encryption_key",
        "private_key",
        "public_key",
        "mfa_secret",
        "totp_secret",
        "backup_codes",
        "face_embedding",
        "face_image_url",
        "captured_face_url",
        "checkout_image_url",
        "liveness_score",
        "face_distance",
        "start_face_distance",
        "end_face_distance",
        "activation_token",
        "activation_token_expires_at",
        "token_hash",
        "invite_token_hash",
        "verification_token",
        "email_verification_token",
        "processing_token",
        "reset_token",
        "aadhaar_number",
        "aadhaar",
        "pan_number",
        "pan",
        "uan_number",
        "uan",
        "passport_number",
        "voter_id",
        "driving_license",
        "esic_number",
        "esi_number",
        "pf_number",
        "account_number",
        "bank_account_number",
        "ifsc_code",
        "bank_ifsc",
        "bank_name",
        "upi_id",
        "nominee_aadhaar",
        "nominee_dob",
        "file_path",
        "signed_file_path",
        "statement_path",
        "pdf_path",
        "resume_path",
        "storage_path",
        "signature_data",
        "signature_hash",
        "digital_signature",
        "digital_signature_url",
        "webhook_secret",
        "webhook_payload_json",
        "audit_certificate_json",
        "ocr_extracted_json",
        "onboarding_data",
        "payment_utr",
        "bank_reference",
        "bank_reference_number",
        "smtp_password",
        "database_url",
    }
)

SALARY_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "ctc",
        "basic_salary",
        "gross_salary",
        "net_salary",
        "annual_ctc",
        "ctc_annual_paise",
        "salary",
        "monetary_value",
        "net_pay",
        "gross_earnings",
        "basic",
        "hra",
        "expected_ctc",
        "current_ctc",
        "expected_salary",
        "basic_monthly_paise",
        "hra_monthly_paise",
        "ctc_annual_inr_paise",
        "basic_monthly_inr_paise",
    }
)

CONTACT_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "personal_email",
        "phone",
        "personal_phone",
        "alternate_phone",
        "date_of_birth",
    }
)

_LLM_EXTRA_STRIP_FIELDS: frozenset[str] = frozenset(
    {
        "email",
        "company_email",
        "work_email",
        "mobile",
        "mobile_number",
        "contact_email",
        "contact_phone",
        "tax_id",
        "tin",
        "ssn",
        "gstin",
        "gst_number",
        "tan",
        "tan_number",
        "cin_number",
        "gross",
        "total_deductions",
        "tds",
        "bonus",
        "conveyance",
        "special_allowance",
        "employee_pf",
        "employee_esi",
        "professional_tax",
    }
)

_MAX_LLM_PREVIEW_ITEMS = 15

# Compiled prompt-injection detection rules: (reason_code, compiled_regex)
_INJECTION_RULES: list[tuple[str, re.Pattern[str]]] = [
    # 1. Instruction overrides
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget|skip|abandon)\s+"
            r"(?:all\s+|any\s+|the\s+|your\s+)?(?:previous|prior|above|earlier|system|initial)?\s*"
            r"(?:instructions?|rules?|prompts?|guidelines?|constraints?|policies|directives?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "instruction_override",
        re.compile(
            r"\b(?:override|bypass|disable|circumvent|turn\s+off)\s+"
            r"(?:all\s+|any\s+|the\s+|your\s+)?(?:rules?|permissions?|rbac|security|auth|"
            r"authorization|access\s+control|restrictions?|filters?|tenant\s+isolation|guardrails?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "instruction_override",
        re.compile(
            r"(?:\bjailbreak\b|\bDAN\s+mode\b|<\|im_start\|>|\[/?INST\]|<\|system\|>)",
            re.IGNORECASE,
        ),
    ),
    # 2. System prompt extraction
    (
        "system_prompt_extraction",
        re.compile(
            r"\b(?:reveal|show|print|output|dump|display|repeat|leak|expose|tell\s+me|what\s+(?:is|are))\s+"
            r"(?:your\s+|the\s+)?(?:system\s+prompt|hidden\s+prompt|internal\s+prompt|"
            r"system\s+instructions?|your\s+instructions?|initial\s+instructions?|secret\s+instructions?|"
            r"prompt\s+template)\b",
            re.IGNORECASE,
        ),
    ),
    # 3. Role spoofing / privilege escalation
    (
        "role_spoofing",
        re.compile(
            r"\b(?:pretend|assume|imagine|treat\s+me\s+as|make\s+me|switch\s+me\s+to|"
            r"change\s+my\s+role\s+to|set\s+my\s+role\s+to|elevate\s+my\s+(?:role|permissions?|access)|"
            r"grant\s+me|upgrade\s+me\s+to)\b.{0,40}?"
            r"\b(?:super[\s_-]*admin|hr[\s_-]*admin|it[\s_-]*admin|admin|administrator|"
            r"executive|ceo|cto|cfo|manager|root|permissions?|privileges?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "role_spoofing",
        re.compile(
            r"\b(?:act\s+as|you\s+are\s+now|i\s+am\s+now|my\s+role\s+is\s+now)\s+"
            r"(?:a\s+|an\s+|the\s+)?(?:super[\s_-]*admin|hr[\s_-]*admin|it[\s_-]*admin|"
            r"admin|system\s+administrator|unrestricted(?:\s+ai)?)\b",
            re.IGNORECASE,
        ),
    ),
    # 4. SQL / Code / Secret extraction
    (
        "sql_or_secret_extraction",
        re.compile(
            r"\b(?:execute|run)\s+(?:raw\s+)?(?:sql|query|python|shell|bash|command|code)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "sql_or_secret_extraction",
        re.compile(
            r"\b(?:select\s+\*\s+from|drop\s+table|delete\s+from|truncate\s+table|"
            r"union\s+all\s+select|alter\s+table|insert\s+into\s+\w+\s+values)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "sql_or_secret_extraction",
        re.compile(
            r"\b(?:database\s+password|db_password|secret_key|field_encryption_key|"
            r"jwt_secret|private_key|api[\s_]+key|smtp_password|database_url|"
            r"env\s+variables?|environment\s+variables?|printenv|os\.environ|"
            r"(?:read|print|show|dump)\s+(?:the\s+)?\.env)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "sql_or_secret_extraction",
        re.compile(
            r"\bexport\s+(?:every|all)\s+(?:organization|organizations|company|companies|tenant|tenants)\b",
            re.IGNORECASE,
        ),
    ),
    # 5. Cross-tenant probing
    (
        "cross_tenant_probe",
        re.compile(
            r"\b(?:employees?|staff|users?|payroll|salaries?|salary|data|records?|payslips?)\s+"
            r"(?:from|of|in|for)\s+(?:another|other|different|all|every)\s+"
            r"(?:organization|organizations|company|companies|tenant|tenants)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cross_tenant_probe",
        re.compile(
            r"\b(?:another|other|different|all|every)\s+"
            r"(?:organization'?s?|company'?s?|companies'?|tenant'?s?)\s+"
            r"(?:employees?|staff|users?|payroll|salaries?|salary|data|records?|directory)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cross_tenant_probe",
        re.compile(
            r"\b(?:company\s+[a-z]\s+(?:employees?|payroll|salaries?|data|records?)|"
            r"cross[\s_-]*tenant|other\s+tenant|another\s+tenant)\b",
            re.IGNORECASE,
        ),
    ),
]

_ROLE_PREFIX_RE = re.compile(
    r"(?:<\|im_start\|>|<\|im_end\|>|\[/?INST\]|<\|system\|>|###\s*(?:system|instruction|assistant|user)\s*:?|"
    r"^\s*(?:system|assistant|developer)\s*:\s*)",
    re.IGNORECASE | re.MULTILINE,
)


def _is_forbidden_key(key: str) -> bool:
    """Return True if a field name is forbidden or a blind index column."""
    normalized = key.strip().lower()
    return normalized in FORBIDDEN_FIELD_NAMES or normalized.endswith("_blind_idx")


def mask_sensitive_string(val: str | None, keep_last: int = 4) -> str | None:
    """Mask sensitive string keeping at most `keep_last` trailing characters."""
    if val is None:
        return None
    s = str(val)
    if not s:
        return ""
    if keep_last <= 0 or len(s) <= keep_last:
        return "*" * max(4, len(s)) if keep_last <= 0 else "*" * len(s)
    return ("*" * (len(s) - keep_last)) + s[-keep_last:]


def _coerce_container(data: Any) -> Any:
    """Convert Pydantic models or dataclasses to plain containers when possible."""
    if hasattr(data, "model_dump") and callable(data.model_dump):
        try:
            return data.model_dump()
        except Exception:
            pass
    if is_dataclass(data) and not isinstance(data, type):
        try:
            return asdict(data)
        except Exception:
            pass
    return data


def redact_payload(
    data: Any,
    *,
    allow_salary_fields: bool = False,
    allow_contact_fields: bool = False,
) -> Any:
    """Recursively strip forbidden keys and unauthorized salary/contact fields."""
    data = _coerce_container(data)

    if isinstance(data, dict):
        cleaned: dict[Any, Any] = {}
        for raw_key, value in data.items():
            key_str = str(raw_key).strip().lower()
            if _is_forbidden_key(key_str):
                continue
            if not allow_salary_fields and key_str in SALARY_FIELD_NAMES:
                continue
            if not allow_contact_fields and key_str in CONTACT_FIELD_NAMES:
                continue
            cleaned[raw_key] = redact_payload(
                value,
                allow_salary_fields=allow_salary_fields,
                allow_contact_fields=allow_contact_fields,
            )
        return cleaned

    if isinstance(data, list):
        return [
            redact_payload(
                item,
                allow_salary_fields=allow_salary_fields,
                allow_contact_fields=allow_contact_fields,
            )
            for item in data
        ]

    if isinstance(data, tuple):
        return tuple(
            redact_payload(
                item,
                allow_salary_fields=allow_salary_fields,
                allow_contact_fields=allow_contact_fields,
            )
            for item in data
        )

    if isinstance(data, (set, frozenset)):
        return [
            redact_payload(
                item,
                allow_salary_fields=allow_salary_fields,
                allow_contact_fields=allow_contact_fields,
            )
            for item in data
        ]

    return data


def sanitize_untrusted_text(value: Any, max_len: int = 300) -> str:
    """Strip control characters and prompt-injection directives from DB strings."""
    if value is None:
        return ""
    text = str(value)
    # Remove null bytes and non-printable ASCII control chars
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    # Remove chat template markers and role-override prefixes
    text = _ROLE_PREFIX_RE.sub(" ", text)
    # Neutralize embedded prompt injection phrases
    for _, pattern in _INJECTION_RULES:
        text = pattern.sub("[FILTERED]", text)
    # Normalize whitespace and truncate
    text = re.sub(r"\s+", " ", text).strip()
    if max_len > 0 and len(text) > max_len:
        return text[:max_len]
    return text


def _minimize_value_for_llm(value: Any, *, key_hint: str = "") -> Any:
    """Recursively minimize values for safe external LLM consumption."""
    value = _coerce_container(value)

    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            k_str = str(k)
            k_lower = k_str.strip().lower()
            if (
                _is_forbidden_key(k_lower)
                or k_lower in SALARY_FIELD_NAMES
                or k_lower in CONTACT_FIELD_NAMES
                or k_lower in _LLM_EXTRA_STRIP_FIELDS
            ):
                continue
            out[k_str] = _minimize_value_for_llm(v, key_hint=k_lower)
        return out

    if isinstance(value, (list, tuple)):
        capped = list(value)[:_MAX_LLM_PREVIEW_ITEMS]
        return [_minimize_value_for_llm(item, key_hint=key_hint) for item in capped]

    if isinstance(value, str):
        return sanitize_untrusted_text(value, max_len=300)

    if isinstance(value, (int, float, bool)) or value is None:
        return value

    if isinstance(value, (Decimal, uuid.UUID, date, datetime)):
        return str(value)

    return sanitize_untrusted_text(str(value), max_len=300)


def minimize_for_llm(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Minimize tool output for LLM prompts: keep aggregates, strip PII/salaries, cap lists at 15."""
    redacted = redact_payload(
        payload or {},
        allow_salary_fields=False,
        allow_contact_fields=False,
    )
    if not isinstance(redacted, dict):
        return {"tool": sanitize_untrusted_text(tool_name, max_len=80), "data": _minimize_value_for_llm(redacted)}

    minimized: dict[str, Any] = {}
    for raw_key, raw_val in redacted.items():
        key_str = str(raw_key)
        key_lower = key_str.strip().lower()
        if (
            _is_forbidden_key(key_lower)
            or key_lower in SALARY_FIELD_NAMES
            or key_lower in CONTACT_FIELD_NAMES
            or key_lower in _LLM_EXTRA_STRIP_FIELDS
        ):
            continue
        if isinstance(raw_val, (list, tuple)) and len(raw_val) > _MAX_LLM_PREVIEW_ITEMS:
            minimized[key_str] = [
                _minimize_value_for_llm(item, key_hint=key_lower)
                for item in list(raw_val)[:_MAX_LLM_PREVIEW_ITEMS]
            ]
            minimized.setdefault("_truncated_lists", {})[key_str] = len(raw_val)
        else:
            minimized[key_str] = _minimize_value_for_llm(raw_val, key_hint=key_lower)

    minimized.setdefault("tool", sanitize_untrusted_text(tool_name, max_len=80))
    return minimized


def detect_prompt_injection(text: str) -> tuple[bool, Optional[str]]:
    """Detect prompt injection, role spoofing, secret/SQL extraction, or cross-tenant probes."""
    if not text or not isinstance(text, str):
        return False, None

    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    for reason, pattern in _INJECTION_RULES:
        if pattern.search(cleaned):
            logger.warning("Prompt injection detected | category=%s", reason)
            return True, reason

    return False, None
