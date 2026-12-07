"""Salary disbursement adapter capability layer (Bank-File Only).

OFC360 Payroll supports bank-file-based salary disbursement exclusively:
- ``BANK_FILE`` (ICICI, HDFC, SBI, and Generic NEFT/RTGS/IMPS corporate bank files
  + manual finance bank-statement / UTR reconciliation)

Direct API/PSP salary payout adapters and webhooks are retired from payroll scope.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import re
from typing import Any

from fastapi import HTTPException, status


@dataclass(frozen=True)
class PayoutCapability:
    """Explicit capability advertisement for active payroll disbursement mode."""

    provider_code: str
    mode: str  # BANK_FILE | MANUAL_RECONCILIATION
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


class PayoutProviderAdapter(ABC):
    """Abstract disbursement adapter interface for bank-file workflows."""

    provider_code: str

    @abstractmethod
    def capability(self) -> PayoutCapability:
        """Describe enabled status, requirements, and supported workflow capabilities."""


class BankFilePayoutAdapter(PayoutProviderAdapter):
    """Supported payroll disbursement mode: bank advice export + UTR reconciliation."""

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


def get_payout_adapter(provider_code: str = "BANK_FILE", **kwargs: Any) -> PayoutProviderAdapter:
    """Return the active bank-file disbursement adapter or fail closed for retired PSP modes."""
    del kwargs
    code = str(provider_code or "BANK_FILE").strip().upper()
    if code in {"BANK_FILE", "MANUAL_RECONCILIATION"}:
        return BankFilePayoutAdapter()
    if code == "RAZORPAYX":
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={
                "code": "DIRECT_PSP_PAYOUT_RETIRED",
                "message": "Direct PSP salary payouts are retired. Use bank-file disbursement and UTR reconciliation.",
            },
        )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Unsupported payout mode '{code}'. Supported: BANK_FILE.",
    )
