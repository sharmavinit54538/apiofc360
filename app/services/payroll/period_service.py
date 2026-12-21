"""Service for managing Payroll Periods (v1 & v2)."""

from __future__ import annotations

import uuid
from typing import Any, Optional
from sqlalchemy import desc, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException, status

from app.models.payroll_models import PayrollPeriod
from app.schemas.payroll_v2.periods import PayrollPeriodCreateRequest


class PayrollPeriodService:
    """Business logic for Payroll Periods."""

    @classmethod
    async def list_periods(
        cls,
        session: AsyncSession,
        company_id: Optional[uuid.UUID] = None,
        page: int = 1,
        limit: int = 20,
        status_filter: Optional[str] = None,
        year: Optional[int] = None,
        month: Optional[int] = None,
        search: Optional[str] = None,
    ) -> dict[str, Any]:
        stmt = select(PayrollPeriod)
        if company_id is not None:
            stmt = stmt.where(PayrollPeriod.company_id == company_id)
        if status_filter:
            stmt = stmt.where(func.upper(PayrollPeriod.status) == status_filter.upper())
        if year:
            stmt = stmt.where(PayrollPeriod.period_year == year)
        if month:
            stmt = stmt.where(PayrollPeriod.period_month == month)
        if search:
            stmt = stmt.where(PayrollPeriod.name.ilike(f"%{search}%"))

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await session.execute(count_stmt)).scalar() or 0

        offset = max(0, (page - 1) * limit)
        stmt = stmt.order_by(desc(PayrollPeriod.period_year), desc(PayrollPeriod.period_month), desc(PayrollPeriod.created_at))
        stmt = stmt.offset(offset).limit(limit)

        result = await session.execute(stmt)
        periods = result.scalars().all()

        return {
            "items": periods,
            "total": total,
            "page": page,
            "limit": limit,
        }

    @classmethod
    async def get_period(
        cls,
        session: AsyncSession,
        period_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollPeriod:
        stmt = select(PayrollPeriod).where(PayrollPeriod.id == period_id)
        if company_id is not None:
            stmt = stmt.where(PayrollPeriod.company_id == company_id)
        result = await session.execute(stmt)
        period = result.scalar_one_or_none()
        if not period:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payroll period '{period_id}' not found.",
            )
        return period

    @classmethod
    async def create_period(
        cls,
        session: AsyncSession,
        payload: PayrollPeriodCreateRequest,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollPeriod:
        # Never allow a tenant-scoped caller to spoof another company_id in the request body
        target_company_id = company_id
        if payload.company_id:
            try:
                req_cid = uuid.UUID(str(payload.company_id))
                if target_company_id is not None and req_cid != target_company_id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Cannot create a payroll period for another company.",
                    )
                if target_company_id is None:
                    target_company_id = req_cid
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Invalid company_id.",
                ) from exc

        # Derive period_month/period_year from start_date if not provided
        p_month = payload.period_month or (payload.start_date.month if payload.start_date else None)
        p_year = payload.period_year or (payload.start_date.year if payload.start_date else None)

        if not p_month or not p_year:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="period_month and period_year are required (provide or derive from start_date)",
            )

        if payload.end_date < payload.start_date:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="end_date must be on or after start_date.",
            )

        if target_company_id is not None:
            overlap = (
                await session.execute(
                    select(PayrollPeriod)
                    .where(
                        PayrollPeriod.company_id == target_company_id,
                        PayrollPeriod.status != "VOID",
                        PayrollPeriod.start_date.isnot(None),
                        PayrollPeriod.end_date.isnot(None),
                        PayrollPeriod.start_date <= payload.end_date,
                        PayrollPeriod.end_date >= payload.start_date,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if overlap is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Payroll period dates overlap with '{overlap.name}' ({overlap.start_date} to {overlap.end_date}).",
                )

        # Defaults: processing_date = end_date, payment_date = pay_date
        processing_date = payload.processing_date or payload.end_date
        payment_date = payload.payment_date or payload.pay_date

        period = PayrollPeriod(
            id=uuid.uuid4(),
            company_id=target_company_id,
            name=payload.name,
            start_date=payload.start_date,
            end_date=payload.end_date,
            pay_date=payload.pay_date,
            processing_date=processing_date,
            payment_date=payment_date,
            period_month=p_month,
            period_year=p_year,
            status="OPEN",
            is_locked=False,
            remarks=payload.remarks,
        )
        session.add(period)
        try:
            await session.commit()
            await session.refresh(period)
        except IntegrityError:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Payroll period for {p_month}/{p_year} already exists for this company.",
            )
        return period
