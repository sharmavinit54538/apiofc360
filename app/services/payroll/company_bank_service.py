"""Service for managing Company Bank Accounts."""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any, List, Optional
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll import StatutoryComplianceConfig
from app.models.payroll_models import CompanyBankAccount
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll_settings_service import PayrollSettingsService

logger = logging.getLogger(__name__)

ALLOWED_COMPANY_BANK_MODES = ("NEFT", "RTGS", "IMPS", "CHEQUE", "CASH")
DEFAULT_COMPANY_BANK_MODES = ["NEFT", "RTGS", "IMPS", "CHEQUE", "CASH"]
IFSC_PATTERN = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")


def _validate_bank_payload(
    *,
    account_number: Optional[str] = None,
    ifsc_code: Optional[str] = None,
    supported_payment_modes: Optional[list[str]] = None,
) -> tuple[Optional[str], Optional[str], Optional[list[str]]]:
    clean_acc = None
    if account_number is not None:
        clean_acc = re.sub(r"\s+", "", str(account_number)).upper()
        if len(clean_acc) < 6 or len(clean_acc) > 34 or not clean_acc.isalnum():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Company bank account number must be 6-34 alphanumeric characters.",
            )
    clean_ifsc = None
    if ifsc_code is not None:
        clean_ifsc = str(ifsc_code).strip().upper()
        if not IFSC_PATTERN.match(clean_ifsc):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid IFSC code format (expected e.g. HDFC0001234).",
            )
    clean_modes = None
    if supported_payment_modes is not None:
        normalized: list[str] = []
        for mode in supported_payment_modes:
            m = str(mode).strip().upper()
            if m == "UPI":
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="UPI payouts are disabled until live provider settlement is configured.",
                )
            if m not in ALLOWED_COMPANY_BANK_MODES:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Unsupported payment mode '{mode}'. Allowed: {', '.join(ALLOWED_COMPANY_BANK_MODES)}",
                )
            if m not in normalized:
                normalized.append(m)
        if not normalized:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="At least one supported payment mode is required.",
            )
        clean_modes = normalized
    return clean_acc, clean_ifsc, clean_modes


class CompanyBankService:
    """Business logic for organizational bank accounts."""

    @classmethod
    async def get_bank_account_metadata(
        cls, session: AsyncSession, company_id: uuid.UUID
    ) -> dict[str, dict[str, Any]]:
        cfg = (
            await session.execute(
                select(StatutoryComplianceConfig).where(
                    StatutoryComplianceConfig.company_id == company_id,
                    StatutoryComplianceConfig.is_active == True,  # noqa: E712
                )
            )
        ).scalars().first()
        if not cfg or not isinstance(cfg.settings_data, dict):
            return {}
        meta = cfg.settings_data.get("company_bank_accounts_meta")
        return dict(meta) if isinstance(meta, dict) else {}

    @classmethod
    async def _set_bank_account_metadata(
        cls,
        session: AsyncSession,
        company_id: uuid.UUID,
        account_id: uuid.UUID,
        *,
        bank_branch: Optional[str] = None,
        supported_payment_modes: Optional[list[str]] = None,
        bank_file_format: Optional[str] = None,
    ) -> None:
        cfg = await PayrollSettingsService.get_active_settings(session, company_id=company_id)
        settings_data = dict(cfg.settings_data or {})
        meta_map = dict(settings_data.get("company_bank_accounts_meta") or {})
        entry = dict(meta_map.get(str(account_id)) or {})
        if bank_branch is not None:
            entry["bank_branch"] = bank_branch.strip()
        if supported_payment_modes is not None:
            entry["supported_payment_modes"] = supported_payment_modes
        if bank_file_format is not None:
            entry["bank_file_format"] = bank_file_format.strip().upper()
        meta_map[str(account_id)] = entry
        settings_data["company_bank_accounts_meta"] = meta_map
        cfg.settings_data = settings_data

    @classmethod
    async def get_company_bank_accounts(
        cls, session: AsyncSession, company_id: uuid.UUID
    ) -> List[CompanyBankAccount]:
        stmt = (
            select(CompanyBankAccount)
            .where(
                CompanyBankAccount.company_id == company_id,
                CompanyBankAccount.is_active == True,  # noqa: E712
            )
            .order_by(CompanyBankAccount.is_primary.desc(), CompanyBankAccount.created_at.asc())
        )
        accounts = list((await session.execute(stmt)).scalars().all())
        if not accounts:
            default_acc = CompanyBankAccount(
                id=uuid.uuid4(),
                company_id=company_id,
                bank_name="HDFC Bank",
                account_number="50200012345678",
                ifsc_code="HDFC0001234",
                account_holder_name="OFC360 Enterprise Solutions Pvt Ltd",
                account_type="CURRENT",
                is_primary=True,
                is_active=True,
            )
            session.add(default_acc)
            await session.commit()
            await session.refresh(default_acc)
            accounts = [default_acc]
        return accounts

    @classmethod
    async def create_company_bank_account(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        bank_name: str,
        account_number: str,
        ifsc_code: str,
        account_holder_name: str,
        account_type: str = "CURRENT",
        bank_branch: Optional[str] = None,
        supported_payment_modes: Optional[list[str]] = None,
        bank_file_format: Optional[str] = None,
        is_primary: bool = False,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> CompanyBankAccount:
        clean_acc, clean_ifsc, clean_modes = _validate_bank_payload(
            account_number=account_number,
            ifsc_code=ifsc_code,
            supported_payment_modes=supported_payment_modes or list(DEFAULT_COMPANY_BANK_MODES),
        )
        existing_active = (
            await session.execute(
                select(CompanyBankAccount).where(
                    CompanyBankAccount.company_id == company_id,
                    CompanyBankAccount.is_active == True,  # noqa: E712
                )
            )
        ).scalars().all()
        if any(str(a.account_number).upper() == clean_acc for a in existing_active):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An active company bank account with this account number already exists.",
            )

        make_primary = bool(is_primary) or (len(existing_active) == 0)
        if make_primary:
            for a in existing_active:
                a.is_primary = False

        acc = CompanyBankAccount(
            id=uuid.uuid4(),
            company_id=company_id,
            bank_name=bank_name.strip(),
            account_number=clean_acc,
            ifsc_code=clean_ifsc,
            account_holder_name=account_holder_name.strip(),
            account_type=(account_type or "CURRENT").strip().upper(),
            is_primary=make_primary,
            is_active=True,
        )
        session.add(acc)
        await session.flush()
        await cls._set_bank_account_metadata(
            session,
            company_id,
            acc.id,
            bank_branch=bank_branch,
            supported_payment_modes=clean_modes,
            bank_file_format=bank_file_format,
        )
        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompanyBankAccount",
            entity_id=acc.id,
            action="CREATE",
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            after_status="ACTIVE",
            reason="Created company payroll bank account",
            extra_data={"bank_name": acc.bank_name, "account_number": clean_acc, "ifsc_code": clean_ifsc},
        )
        await session.commit()
        await session.refresh(acc)
        return acc

    @classmethod
    async def update_company_bank_account(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        account_id: uuid.UUID,
        updates: dict[str, Any],
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> CompanyBankAccount:
        acc = (
            await session.execute(
                select(CompanyBankAccount).where(
                    CompanyBankAccount.id == account_id,
                    CompanyBankAccount.company_id == company_id,
                )
            )
        ).scalar_one_or_none()
        if not acc:
            raise HTTPException(status_code=404, detail="Company bank account not found.")

        clean_acc, clean_ifsc, clean_modes = _validate_bank_payload(
            account_number=updates.get("account_number"),
            ifsc_code=updates.get("ifsc_code"),
            supported_payment_modes=updates.get("supported_payment_modes"),
        )
        if clean_acc is not None:
            acc.account_number = clean_acc
        if clean_ifsc is not None:
            acc.ifsc_code = clean_ifsc
        if updates.get("bank_name"):
            acc.bank_name = str(updates["bank_name"]).strip()
        if updates.get("account_holder_name"):
            acc.account_holder_name = str(updates["account_holder_name"]).strip()
        if updates.get("account_type"):
            acc.account_type = str(updates["account_type"]).strip().upper()
        if updates.get("is_primary") is True:
            others = (
                await session.execute(
                    select(CompanyBankAccount).where(
                        CompanyBankAccount.company_id == company_id,
                        CompanyBankAccount.id != account_id,
                    )
                )
            ).scalars().all()
            for o in others:
                o.is_primary = False
            acc.is_primary = True
        if "is_active" in updates and updates["is_active"] is not None:
            acc.is_active = bool(updates["is_active"])

        await cls._set_bank_account_metadata(
            session,
            company_id,
            acc.id,
            bank_branch=updates.get("bank_branch"),
            supported_payment_modes=clean_modes,
            bank_file_format=updates.get("bank_file_format"),
        )
        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompanyBankAccount",
            entity_id=acc.id,
            action="UPDATE",
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            reason="Updated company payroll bank account",
            extra_data={"bank_name": acc.bank_name, "ifsc_code": acc.ifsc_code},
        )
        await session.commit()
        await session.refresh(acc)
        return acc

    @classmethod
    async def deactivate_company_bank_account(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        account_id: uuid.UUID,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
    ) -> dict[str, str]:
        accounts = (
            await session.execute(
                select(CompanyBankAccount).where(
                    CompanyBankAccount.company_id == company_id,
                    CompanyBankAccount.is_active == True,  # noqa: E712
                )
            )
        ).scalars().all()
        target = next((a for a in accounts if a.id == account_id), None)
        if not target:
            raise HTTPException(status_code=404, detail="Company bank account not found.")
        if len(accounts) <= 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot deactivate the sole active company bank account.",
            )
        target.is_active = False
        if target.is_primary:
            target.is_primary = False
            replacement = next((a for a in accounts if a.id != account_id), None)
            if replacement:
                replacement.is_primary = True
        await PayrollAuditService.log_event(
            session=session,
            entity_type="CompanyBankAccount",
            entity_id=target.id,
            action="DEACTIVATE",
            company_id=company_id,
            actor_id=actor_id,
            actor_role=actor_role,
            before_status="ACTIVE",
            after_status="INACTIVE",
            reason="Deactivated company payroll bank account",
        )
        await session.commit()
        return {"id": str(account_id), "status": "INACTIVE"}
