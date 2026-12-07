"""Provider-independent salary payout adapter architecture (Task 02).

Supports:
- ``BANK_FILE`` (NEFT/RTGS/IMPS/ICICI/HDFC/SBI bank advice + manual reconciliation)
- ``MANUAL_RECONCILIATION`` (authorized finance bank-feed / UTR upload)
- ``RAZORPAYX`` (official RazorpayX Contacts / Fund Accounts / Payouts REST API v1
  with idempotency key ``X-Payout-Idempotency``, Constant-time HMAC-SHA256
  ``X-Razorpay-Signature`` verification, and explicit enablement gating)

API-based automatic salary payouts remain DISABLED unless explicitly enabled
AND valid payout PSP credentials + source account are configured. This module
never initiates live disbursements without authorization and never confuses SaaS
billing credentials with salary payout settlement authority.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import re
from typing import Any, Optional

import httpx
from fastapi import HTTPException, status


_AUTH_SECRET_RE = re.compile(r"(Basic\s+[A-Za-z0-9+/=]+|Bearer\s+[A-Za-z0-9._-]+)", re.IGNORECASE)


@dataclass(frozen=True)
class PayoutCapability:
    """Explicit capability advertisement per disbursement mode / provider."""

    provider_code: str
    mode: str  # BANK_FILE | MANUAL_RECONCILIATION | PSP_API
    enabled: bool
    supports_account_validation: bool
    supports_status_poll: bool
    supports_signed_webhooks: bool
    requires_external_credentials: bool
    credential_configured: bool
    missing_requirements: tuple[str, ...] = ()


def mask_account_number(account_number: str | None) -> str:
    """Return masked bank account number exposing only the trailing 4 digits."""
    digits = re.sub(r"\s+", "", str(account_number or ""))
    if len(digits) <= 4:
        return "****"
    return ("*" * (len(digits) - 4)) + digits[-4:]


def sanitize_provider_message(message: Any, *secrets: str) -> str:
    """Redact credentials, tokens, and full account strings from logs/errors."""
    text = str(message or "")
    for sec in secrets:
        clean = str(sec or "").strip()
        if len(clean) >= 6:
            text = text.replace(clean, "[REDACTED_SECRET]")
    text = _AUTH_SECRET_RE.sub("[REDACTED_AUTH]", text)
    return text[:500]


class PayoutProviderAdapter(ABC):
    """Abstract payout provider interface decoupling PaymentBatchService from transport."""

    provider_code: str

    @abstractmethod
    def capability(self) -> PayoutCapability:
        """Describe enabled status, requirements, and supported provider operations."""

    @abstractmethod
    async def initiate_payout(
        self,
        *,
        company_id: str,
        batch_id: str,
        item_id: str,
        employee_id: str,
        account_holder_name: str,
        account_number: str,
        ifsc_code: str,
        amount_paise: int,
        payment_mode: str,
        idempotency_key: str,
        narration: str,
    ) -> dict[str, Any]:
        """Dispatch single-employee payout or fail cleanly with canonical status."""

    @abstractmethod
    async def fetch_payout_status(self, *, provider_payout_id: str) -> dict[str, Any]:
        """Fetch canonical payout status (`PROCESSING` | `PAID` | `FAILED` | `REVERSED` | `UNKNOWN`)."""

    @abstractmethod
    def verify_webhook_signature(self, *, raw_body: bytes, signature: str | None) -> bool:
        """Verify signed provider callback payload via constant-time HMAC comparison."""

    @abstractmethod
    def parse_webhook_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Extract canonical event_id, payout_id, reference_id, status, amount_paise, utr, reason."""


class BankFilePayoutAdapter(PayoutProviderAdapter):
    """Supported verified default: bank advice file download + authorized UTR reconciliation."""

    provider_code = "BANK_FILE"

    def capability(self) -> PayoutCapability:
        return PayoutCapability(
            provider_code=self.provider_code,
            mode="BANK_FILE",
            enabled=True,
            supports_account_validation=False,
            supports_status_poll=False,
            supports_signed_webhooks=False,
            requires_external_credentials=False,
            credential_configured=True,
        )

    async def initiate_payout(self, **kwargs: Any) -> dict[str, Any]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="BANK_FILE mode uses generate_bank_file + manual/UTR bank-feed reconciliation rather than real-time PSP initiation.",
        )

    async def fetch_payout_status(self, *, provider_payout_id: str) -> dict[str, Any]:
        return {"status": "UNKNOWN", "provider_payout_id": provider_payout_id, "reason": "Manual bank-feed reconciliation required."}

    def verify_webhook_signature(self, *, raw_body: bytes, signature: str | None) -> bool:
        return False

    def parse_webhook_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise HTTPException(status_code=400, detail="BANK_FILE provider does not accept external webhooks.")


class RazorpayXPayoutAdapter(PayoutProviderAdapter):
    """RazorpayX API v1 Payouts adapter (requires dedicated RazorpayX account & secrets).

    Never uses OFC360 SaaS subscription keys as salary disbursement authority.
    Official API base: https://api.razorpay.com/v1
    """

    provider_code = "RAZORPAYX"

    def __init__(
        self,
        *,
        key_id: Optional[str] = None,
        key_secret: Optional[str] = None,
        source_account_number: Optional[str] = None,
        webhook_secret: Optional[str] = None,
        enabled: Optional[bool] = None,
        api_base_url: Optional[str] = None,
        timeout_seconds: float = 8.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.key_id = (key_id if key_id is not None else os.getenv("RAZORPAYX_KEY_ID", "")).strip()
        self.key_secret = (key_secret if key_secret is not None else os.getenv("RAZORPAYX_KEY_SECRET", "")).strip()
        self.source_account_number = (
            source_account_number if source_account_number is not None else os.getenv("RAZORPAYX_ACCOUNT_NUMBER", "")
        ).strip()
        self.webhook_secret = (
            webhook_secret if webhook_secret is not None else os.getenv("RAZORPAYX_WEBHOOK_SECRET", "")
        ).strip()
        raw_enabled = os.getenv("PAYROLL_PSP_PAYOUTS_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
        self.enabled = raw_enabled if enabled is None else bool(enabled)
        self.api_base_url = (api_base_url or os.getenv("RAZORPAYX_API_BASE_URL") or "https://api.razorpay.com/v1").rstrip("/")
        self.timeout_seconds = float(timeout_seconds)
        self._transport = transport

    def capability(self) -> PayoutCapability:
        missing: list[str] = []
        if not self.enabled:
            missing.append("PAYROLL_PSP_PAYOUTS_ENABLED=true")
        if not self.key_id:
            missing.append("RAZORPAYX_KEY_ID")
        if not self.key_secret:
            missing.append("RAZORPAYX_KEY_SECRET")
        if not self.source_account_number:
            missing.append("RAZORPAYX_ACCOUNT_NUMBER")
        creds_ok = bool(self.key_id and self.key_secret and self.source_account_number)
        return PayoutCapability(
            provider_code=self.provider_code,
            mode="PSP_API",
            enabled=bool(self.enabled and creds_ok),
            supports_account_validation=False,
            supports_status_poll=True,
            supports_signed_webhooks=bool(self.webhook_secret),
            requires_external_credentials=True,
            credential_configured=creds_ok,
            missing_requirements=tuple(missing),
        )

    def _require_enabled(self) -> None:
        cap = self.capability()
        if not cap.enabled:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "PAYOUT_PROVIDER_NOT_CONFIGURED",
                    "provider": self.provider_code,
                    "message": "Automated PSP salary disbursement is disabled or missing authorized RazorpayX credentials.",
                    "missing_requirements": list(cap.missing_requirements),
                },
            )

    def _client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "base_url": self.api_base_url,
            "auth": (self.key_id, self.key_secret),
            "timeout": httpx.Timeout(connect=3.0, read=self.timeout_seconds, write=self.timeout_seconds, pool=3.0),
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    @staticmethod
    def map_status(raw_status: str | None) -> str:
        s = str(raw_status or "").strip().lower()
        if s in {"processed", "paid"}:
            return "PAID"
        if s in {"failed", "rejected", "cancelled"}:
            return "FAILED"
        if s in {"reversed"}:
            return "REVERSED"
        if s in {"queued", "pending", "processing"}:
            return "PROCESSING"
        return "UNKNOWN"

    async def initiate_payout(
        self,
        *,
        company_id: str,
        batch_id: str,
        item_id: str,
        employee_id: str,
        account_holder_name: str,
        account_number: str,
        ifsc_code: str,
        amount_paise: int,
        payment_mode: str,
        idempotency_key: str,
        narration: str,
    ) -> dict[str, Any]:
        self._require_enabled()
        if type(amount_paise) is not int or amount_paise <= 0:
            raise HTTPException(status_code=422, detail="Payout amount_paise must be positive integer.")

        mode = str(payment_mode or "NEFT").strip().upper()
        if mode not in {"NEFT", "RTGS", "IMPS", "UPI"}:
            mode = "NEFT"

        headers = {
            "X-Payout-Idempotency": idempotency_key[:36],
            "Content-Type": "application/json",
        }
        try:
            async with self._client() as client:
                c_resp = await client.post(
                    "/contacts",
                    json={
                        "name": account_holder_name[:120],
                        "type": "employee",
                        "reference_id": f"{company_id}:{employee_id}"[:40],
                    },
                )
                if c_resp.status_code >= 400:
                    raise HTTPException(
                        status_code=502,
                        detail=f"PSP contact creation failed ({c_resp.status_code}): {sanitize_provider_message(c_resp.text, self.key_secret)}",
                    )
                contact_id = c_resp.json().get("id")
                fa_resp = await client.post(
                    "/fund_accounts",
                    json={
                        "contact_id": contact_id,
                        "account_type": "bank_account",
                        "bank_account": {
                            "name": account_holder_name[:120],
                            "ifsc": ifsc_code.strip().upper(),
                            "account_number": account_number.strip(),
                        },
                    },
                )
                if fa_resp.status_code >= 400:
                    raise HTTPException(
                        status_code=502,
                        detail=f"PSP fund account registration failed ({fa_resp.status_code}): {sanitize_provider_message(fa_resp.text, self.key_secret)}",
                    )
                fund_account_id = fa_resp.json().get("id")
                p_resp = await client.post(
                    "/payouts",
                    headers=headers,
                    json={
                        "account_number": self.source_account_number,
                        "fund_account_id": fund_account_id,
                        "amount": amount_paise,
                        "currency": "INR",
                        "mode": mode,
                        "purpose": "salary",
                        "queue_if_low_balance": False,
                        "reference_id": item_id[:40],
                        "narration": narration[:30],
                        "notes": {
                            "company_id": company_id,
                            "batch_id": batch_id,
                            "item_id": item_id,
                        },
                    },
                )
        except httpx.TimeoutException as exc:
            # Ambiguous network outcome MUST record UNKNOWN so retries are blocked until reconciliation.
            return {
                "status": "UNKNOWN",
                "provider_payout_id": None,
                "utr_number": None,
                "reason": f"PSP timeout; status UNKNOWN pending reconciliation ({type(exc).__name__})",
            }
        except httpx.HTTPError as exc:
            return {
                "status": "UNKNOWN",
                "provider_payout_id": None,
                "utr_number": None,
                "reason": sanitize_provider_message(f"PSP HTTP error; status UNKNOWN: {exc}", self.key_secret),
            }

        if p_resp.status_code in {401, 403}:
            raise HTTPException(status_code=502, detail="PSP authentication rejected.")
        if p_resp.status_code >= 500:
            # 5xx response after sending payout request must be treated as UNKNOWN until status poll.
            return {
                "status": "UNKNOWN",
                "provider_payout_id": None,
                "utr_number": None,
                "reason": f"PSP server error HTTP {p_resp.status_code}; reconcile before retrying.",
            }
        data = p_resp.json()
        if p_resp.status_code >= 400:
            err_msg = (data.get("error") or {}).get("description") or sanitize_provider_message(p_resp.text, self.key_secret)
            return {
                "status": "FAILED",
                "provider_payout_id": None,
                "utr_number": None,
                "failure_code": (data.get("error") or {}).get("code") or f"HTTP_{p_resp.status_code}",
                "reason": str(err_msg)[:500],
            }

        mapped = self.map_status(data.get("status"))
        return {
            "status": mapped,
            "provider_payout_id": data.get("id"),
            "utr_number": data.get("utr"),
            "failure_code": (data.get("status_details") or {}).get("reason"),
            "reason": (data.get("status_details") or {}).get("description"),
        }

    async def fetch_payout_status(self, *, provider_payout_id: str) -> dict[str, Any]:
        self._require_enabled()
        try:
            async with self._client() as client:
                resp = await client.get(f"/payouts/{provider_payout_id}")
        except httpx.HTTPError as exc:
            return {
                "status": "UNKNOWN",
                "provider_payout_id": provider_payout_id,
                "reason": sanitize_provider_message(f"PSP status lookup failed: {exc}", self.key_secret),
            }
        if resp.status_code >= 400:
            return {
                "status": "UNKNOWN" if resp.status_code >= 500 else "FAILED",
                "provider_payout_id": provider_payout_id,
                "reason": f"PSP returned HTTP {resp.status_code}",
            }
        data = resp.json()
        return {
            "status": self.map_status(data.get("status")),
            "provider_payout_id": data.get("id") or provider_payout_id,
            "utr_number": data.get("utr"),
            "amount_paise": data.get("amount"),
            "failure_code": (data.get("status_details") or {}).get("reason"),
            "reason": (data.get("status_details") or {}).get("description"),
        }

    def verify_webhook_signature(self, *, raw_body: bytes, signature: str | None) -> bool:
        secret = self.webhook_secret
        if not secret or not signature:
            return False
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, str(signature).strip().lower())

    def parse_webhook_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        event_name = str(payload.get("event") or "").strip().lower()
        entity = ((payload.get("payload") or {}).get("payout") or {}).get("entity") or {}
        if not isinstance(entity, dict) or not entity:
            raise HTTPException(status_code=400, detail="Invalid RazorpayX webhook payload: missing payout.entity")
        event_id = str(payload.get("event_id") or payload.get("id") or "").strip()
        if not event_id:
            # Deterministic fallback event fingerprint scoped to provider payload
            event_id = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:64]
        status_from_event = {
            "payout.processed": "PAID",
            "payout.failed": "FAILED",
            "payout.rejected": "FAILED",
            "payout.reversed": "REVERSED",
            "payout.queued": "PROCESSING",
            "payout.pending": "PROCESSING",
        }.get(event_name)
        mapped = status_from_event or self.map_status(entity.get("status"))
        notes = entity.get("notes") if isinstance(entity.get("notes"), dict) else {}
        return {
            "provider": self.provider_code,
            "event_id": event_id,
            "event_type": event_name or f"payout.{mapped.lower()}",
            "provider_payout_id": entity.get("id"),
            "reference_id": entity.get("reference_id") or notes.get("item_id"),
            "batch_id": notes.get("batch_id"),
            "company_id": notes.get("company_id"),
            "status": mapped,
            "amount_paise": entity.get("amount"),
            "utr_number": entity.get("utr"),
            "failure_code": (entity.get("status_details") or {}).get("reason"),
            "reason": (entity.get("status_details") or {}).get("description") or entity.get("failure_reason"),
        }


def get_payout_adapter(provider_code: str = "BANK_FILE", **kwargs: Any) -> PayoutProviderAdapter:
    code = str(provider_code or "BANK_FILE").strip().upper()
    if code == "BANK_FILE":
        return BankFilePayoutAdapter()
    if code == "RAZORPAYX":
        return RazorpayXPayoutAdapter(**kwargs)
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Unsupported payout provider '{code}'. Supported: BANK_FILE, RAZORPAYX.",
    )
