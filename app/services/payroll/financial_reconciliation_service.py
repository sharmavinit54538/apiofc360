"""Phase-one financial source registry. Internal service, not an API boundary.

Only exact INR arrear/variable-input rows are supported. Caller must have
validated actor permissions and hold its owner row lock. Always lock owner,
then original business rows in (type,id) order, then registry/reservation rows.
No commit here. On failure the outer financial transaction must roll back.
No historical backfill, partial consumption, or accounting reversals here.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.payroll import PayrollRun, PayrollAuditLog
from app.models.payroll_models import (
    ArrearLedger, VariableInput, PayrollPeriod, FullAndFinalSettlement, PayrollRunEmployee,
    PayrollFinancialSource, PayrollFinancialReservation,
)


class FinancialReconciliationService:
    TYPES = {"ARREAR": ArrearLedger, "VARIABLE_INPUT": VariableInput}
    ACTIVE = ("RESERVED", "CONSUMED")

    @staticmethod
    def conflict(code: str, message: str):
        raise HTTPException(status_code=409, detail={"code": code, "message": message})

    @staticmethod
    def require_uuid(value):
        if not isinstance(value, uuid.UUID) or not value.int:
            raise HTTPException(status_code=422, detail="Valid financial identifier required.")
        return value

    @staticmethod
    def amount(value):
        if type(value) is not int or not -(2**63) <= value < 2**63 or value == 0:
            raise HTTPException(status_code=422, detail="A nonzero signed integer-paise amount is required.")
        return value

    @staticmethod
    def digest(data):
        return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    @classmethod
    async def _owner(cls, session, company_id, owner_type, owner_id, actor_id):
        for value in (company_id, owner_id, actor_id):
            cls.require_uuid(value)
        # Authorization remains at trusted caller boundary. The owner record is
        # independently scoped and locked here; an actor UUID is not a permission.
        if owner_type not in ("PAYROLL_RUN", "FNF_SETTLEMENT"):
            raise HTTPException(status_code=422, detail="Unsupported financial owner.")
        model = PayrollRun if owner_type == "PAYROLL_RUN" else FullAndFinalSettlement
        owner = (await session.execute(select(model).where(model.id == owner_id, model.company_id == company_id)
                 .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if owner is None:
            raise HTTPException(status_code=404, detail="Financial owner not found.")
        if owner_type == "PAYROLL_RUN":
            if owner.status != "PROCESSING" or owner.is_locked or owner.currency != "INR":
                cls.conflict("FINANCIAL_OWNER_STATE", "Only an active INR payroll processing claim may post sources.")
            if actor_id not in (owner.processed_by, owner.created_by, owner.run_by):
                raise HTTPException(status_code=403, detail="Payroll actor does not match processing attribution.")
        else:
            # No FnF consumer can use this service until the remaining salary,
            # statutory and accounting reconciliation protocol is integrated.
            cls.conflict("FNF_RECONCILIATION_REQUIRED", "FnF source consumption is not enabled in phase one.")
        return owner

    @classmethod
    async def _read_business_row(cls, session, owner, kind, row_id, employee_id, expected_amount):
        cls.require_uuid(row_id); cls.require_uuid(employee_id); cls.amount(expected_amount)
        model = cls.TYPES.get(kind)
        if model is None:
            cls.conflict("UNSUPPORTED_FINANCIAL_SOURCE", "Source type requires a separate reconciliation adapter.")
        row = (await session.execute(select(model).where(model.id == row_id, model.company_id == owner.company_id,
                    model.employee_id == employee_id).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Financial source not found in tenant.")
        emp = await session.get(Employee, employee_id)
        period = await session.get(PayrollPeriod, owner.period_id)
        if (emp is None or emp.is_deleted or emp.company_id != owner.company_id or emp.legal_entity_id != owner.legal_entity_id
                or period is None or period.company_id != owner.company_id or period.legal_entity_id != owner.legal_entity_id):
            cls.conflict("FINANCIAL_SCOPE_MISMATCH", "Employee or period scope mismatch.")
        if row.amount_paise != expected_amount:
            cls.conflict("FINANCIAL_SOURCE_AMOUNT_MISMATCH", "Source amount changed after calculation.")
        if kind == "ARREAR":
            if row.status != "PENDING" or row.applied_run_id is not None or row.applied_at is not None or row.target_period_id not in (None, owner.period_id):
                cls.conflict("FINANCIAL_SOURCE_ALREADY_APPLIED", "Arrear is not eligible for this run.")
            snap = {"type": str(row.type), "source_period": str(row.source_period_id or ""), "target_period": str(row.target_period_id or "")}
        else:
            if row.status != "APPROVED" or row.is_locked or row.period_id != owner.period_id or expected_amount < 0:
                cls.conflict("FINANCIAL_SOURCE_NOT_APPROVED", "Variable input is not eligible for this run.")
            snap = {"type": str(row.type), "approved_by": str(row.approved_by or ""), "approved_at": str(row.approved_at or "")}
        # Existing pre-registry payroll snapshots may already own this row.
        # Never assume a missing new reservation makes old postings available.
        prior = (await session.execute(select(PayrollRunEmployee, PayrollRun.period_id)
            .join(PayrollRun, PayrollRunEmployee.run_id == PayrollRun.id)
            .where(PayrollRun.company_id == owner.company_id,
                   PayrollRunEmployee.employee_id == employee_id,
                   PayrollRunEmployee.run_id != owner.id))).all()
        field = "arrears" if kind == "ARREAR" else "variable_inputs"
        for posting, period_id in prior:
            snapshot = posting.applied_inputs_snapshot
            historical = snapshot.get(field) if isinstance(snapshot, dict) else None
            if not isinstance(historical, list):
                if period_id == owner.period_id:
                    cls.conflict("HISTORICAL_SOURCE_RECONCILIATION_REQUIRED", "Prior payroll posting has no reliable source snapshot.")
                continue
            if any(isinstance(item, dict) and str(item.get("id")) == str(row_id) for item in historical):
                cls.conflict("HISTORICAL_SOURCE_ALREADY_POSTED", "Source exists in a prior payroll posting; reconcile before reuse.")
        historical_fnf = await session.scalar(select(FullAndFinalSettlement.id).where(
            FullAndFinalSettlement.company_id == owner.company_id,
            FullAndFinalSettlement.employee_id == employee_id,
            FullAndFinalSettlement.status.in_(("FINALIZED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "SETTLED"))).limit(1))
        if historical_fnf is not None:
            cls.conflict("HISTORICAL_FNF_RECONCILIATION_REQUIRED", "Existing finalized settlement requires source reconciliation before new adjustments.")
        snap.update({"updated_at": str(row.updated_at or ""), "amount_paise": expected_amount})
        return row, snap

    @classmethod
    async def get_financial_source(cls, session, *, company_id, employee_id, source_type, source_id, lock=False):
        for value in (company_id, employee_id, source_id): cls.require_uuid(value)
        q = select(PayrollFinancialSource).where(PayrollFinancialSource.company_id == company_id,
            PayrollFinancialSource.employee_id == employee_id, PayrollFinancialSource.source_type == source_type,
            PayrollFinancialSource.source_id == source_id)
        if lock: q = q.with_for_update().execution_options(populate_existing=True)
        return (await session.execute(q)).scalar_one_or_none()

    @classmethod
    async def _reserve(cls, session, owner, actor_id, entry, snap):
        kind, row_id, employee_id, amount = entry
        version = cls.digest(snap)
        source = await cls.get_financial_source(session, company_id=owner.company_id, employee_id=employee_id,
                                              source_type=kind, source_id=row_id, lock=True)
        if source is None:
            source = PayrollFinancialSource(id=uuid.uuid4(), company_id=owner.company_id, employee_id=employee_id,
                legal_entity_id=owner.legal_entity_id, payroll_period_id=owner.period_id, source_type=kind,
                source_id=row_id, amount_paise=amount, currency="INR", source_version=version, source_snapshot=snap)
            session.add(source)
            await session.flush()
        elif (source.amount_paise != amount or source.source_version != version or source.currency != "INR"
              or source.payroll_period_id != owner.period_id or source.legal_entity_id != owner.legal_entity_id):
            cls.conflict("FINANCIAL_SOURCE_VERSION_MISMATCH", "Registered source changed; manual reconciliation required.")
        active = (await session.execute(select(PayrollFinancialReservation).where(
            PayrollFinancialReservation.financial_source_id == source.id,
            PayrollFinancialReservation.status.in_(cls.ACTIVE)).with_for_update())).scalar_one_or_none()
        if active is not None:
            cls.conflict("FINANCIAL_SOURCE_ALREADY_RESERVED", "Source already has a financial owner; do not post it again.")
        res = PayrollFinancialReservation(id=uuid.uuid4(), financial_source_id=source.id, company_id=owner.company_id,
            employee_id=employee_id, owner_type="PAYROLL_RUN", payroll_run_id=owner.id,
            reserved_amount_paise=amount, consumed_amount_paise=0, currency="INR", status="RESERVED",
            idempotency_key=cls.digest([str(owner.id), str(source.id)]), reserved_by=actor_id)
        session.add(res)
        return res

    @classmethod
    async def consume_payroll_postings(cls, session: AsyncSession, *, company_id, run_id, actor_id, entries):
        """Reserve and consume exact sources alongside caller's actual postings.

        entries: (kind, business UUID, employee UUID, signed amount). Only
        call after the employee posting is built, before the calculation commit.
        Replays use PayrollRunService's committed-run verifier, not this method.
        """
        if not entries: return []
        owner = await cls._owner(session, company_id, "PAYROLL_RUN", run_id, actor_id)
        normalized = sorted(entries, key=lambda e: (e[0], str(e[1])))
        if len({(e[0], e[1]) for e in normalized}) != len(normalized):
            cls.conflict("DUPLICATE_FINANCIAL_SOURCE", "Duplicate source in calculation postings.")
        # Nested rollback protects this service's writes; caller must still
        # abort its entire calculation on any failure, including integrity errors.
        async with session.begin_nested():
            locked = []
            for entry in normalized:
                _, snap = await cls._read_business_row(session, owner, *entry)
                locked.append((entry, snap))
            reserved = [await cls._reserve(session, owner, actor_id, entry, snap) for entry, snap in locked]
            await session.flush()
            now = datetime.now(timezone.utc)
            for res in reserved:
                res.status = "CONSUMED"
                res.consumed_amount_paise = res.reserved_amount_paise
                res.consumed_at = now
                session.add(PayrollAuditLog(entity_type="FinancialReservation", entity_id=res.id, company_id=company_id,
                    actor_id=actor_id, action="SOURCE_CONSUMED", old_status="RESERVED", new_status="CONSUMED",
                    extra_data={"run_id": str(run_id), "source_id": str(res.financial_source_id), "amount_paise": res.reserved_amount_paise}))
            await session.flush()
        return reserved

    @classmethod
    async def assert_run_reversal_not_required(cls, session, run):
        found = await session.scalar(select(PayrollFinancialReservation.id).where(
            PayrollFinancialReservation.company_id == run.company_id,
            PayrollFinancialReservation.payroll_run_id == run.id,
            PayrollFinancialReservation.status.in_(cls.ACTIVE)).limit(1))
        if found is not None:
            cls.conflict("FINANCIAL_REVERSAL_REQUIRED", "Run has registered financial postings; authorized accounting reversal is not implemented.")

    @classmethod
    async def assert_source_unowned(cls, session, *, company_id, employee_id, source_type, source_id):
        source = await cls.get_financial_source(session, company_id=company_id, employee_id=employee_id,
            source_type=source_type, source_id=source_id, lock=True)
        if source is None: return
        found = await session.scalar(select(PayrollFinancialReservation.id).where(
            PayrollFinancialReservation.financial_source_id == source.id,
            PayrollFinancialReservation.status.in_(cls.ACTIVE)).limit(1))
        if found is not None:
            cls.conflict("FINANCIAL_SOURCE_OWNED", "Registered source has an active financial owner.")
