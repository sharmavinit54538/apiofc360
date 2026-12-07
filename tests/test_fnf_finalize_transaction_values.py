from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4
import pytest
from app.services.payroll.full_and_final_service import FullAndFinalService as F
from app.services.payroll.salary_ownership_service import SalaryOwnershipService
import sys

@pytest.mark.asyncio
@pytest.mark.parametrize('fail',[False,True])
async def test_command_commit_or_rollback(monkeypatch,fail):
    # Command boundary test only: source checks and domain writes are mocked.
    # Does not prove production statutory/loan/encashment posting.
    session=SimpleNamespace(commit=AsyncMock(),rollback=AsyncMock(),refresh=AsyncMock())
    owner=SimpleNamespace(status='APPROVED',company_id=uuid4(),last_working_date=date(2026,12,1))
    monkeypatch.setattr(F,'get_settlement',AsyncMock(return_value=owner))
    monkeypatch.setattr(F,'_require_reconciled_breakup',Mock())
    monkeypatch.setattr(F,'_assert_current_snapshot',AsyncMock())
    monkeypatch.setitem(sys.modules,'app.services.fnf_calculation_service',SimpleNamespace(FnfCalculationService=SimpleNamespace(enforce_settlement_maker_checker=AsyncMock())))
    monkeypatch.setattr(SalaryOwnershipService,'acquire',AsyncMock())
    from app.services.payroll.full_and_final_service import FnFStateMachine
    monkeypatch.setattr(FnFStateMachine,'assert_transition',Mock())
    write=AsyncMock(side_effect=RuntimeError('synthetic failed write') if fail else None)
    monkeypatch.setattr(F,'_write_finalization',write)
    if fail:
        with pytest.raises(RuntimeError): await F.finalize_settlement(session,uuid4(),user_id=uuid4(),company_id=owner.company_id)
        session.rollback.assert_awaited_once();session.commit.assert_not_awaited()
    else:
        assert await F.finalize_settlement(session,uuid4(),user_id=uuid4(),company_id=owner.company_id) is owner
        session.commit.assert_awaited_once();session.rollback.assert_not_awaited()

@pytest.mark.asyncio
async def test_double_finalize_rejected_before_writes(monkeypatch):
    from fastapi import HTTPException
    session=SimpleNamespace(commit=AsyncMock(),rollback=AsyncMock(),refresh=AsyncMock())
    owner=SimpleNamespace(status='FINALIZED',company_id=uuid4())
    monkeypatch.setattr(F,'get_settlement',AsyncMock(return_value=owner))
    write=AsyncMock();monkeypatch.setattr(F,'_write_finalization',write)
    with pytest.raises(HTTPException): await F.finalize_settlement(session,uuid4(),user_id=uuid4(),company_id=owner.company_id)
    write.assert_not_awaited();session.commit.assert_not_awaited();session.rollback.assert_awaited_once()
