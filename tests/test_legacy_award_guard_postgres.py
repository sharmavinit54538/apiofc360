"""Actual legacy writer regression on disposable PostgreSQL only."""
import uuid
import pytest
from fastapi import HTTPException
from app.api.payroll.services.bonus_service import BonusService
from app.api.payroll.services.reimbursement_service import ReimbursementService
from app.models.payroll import BonusAward, ReimbursementClaim
from app.services.payroll.fnf_remaining_posting_service import FnfRemainingPostingService as P
from app.services.expense_access import ExpenseActor
from app.services.expense_service import ExpenseService
from test_financial_registry_postgres import registry_session
from test_fnf_remaining_posting_postgres import seed, finish, verify_posted


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["bonus_approve", "bonus_reject", "claim_approve", "claim_reject", "expense_reject"])
async def test_posted_legacy_write_rejected(registry_session, operation):
    db = registry_session
    args, ids = await seed(db)
    async with P.posting_transaction(db, **args) as owner:
        finish(owner, args["actor_id"])
    await db.commit()
    bonus = BonusService(db, company_id=args["company_id"], actor_id=args["actor_id"])
    claim = ReimbursementService(db, company_id=args["company_id"], actor_id=args["actor_id"])
    expense = ExpenseService(db, ExpenseActor(user_id=args["actor_id"], company_id=args["company_id"], role="finance_admin", permissions=frozenset({"expenses:approve"}), permissions_explicit=True))
    actions = {"bonus_approve": lambda: bonus.approve_bonus(str(ids[2])),
               "bonus_reject": lambda: bonus.reject_bonus(str(ids[2])),
               "claim_approve": lambda: claim.approve_claim(str(ids[3])),
               "claim_reject": lambda: claim.reject_claim(str(ids[3])),
               "expense_reject": lambda: expense.transition(ids[3], "REJECTED", reason="review")}
    with pytest.raises(HTTPException) as error:
        await actions[operation]()
    assert error.value.status_code == 409
    assert error.value.detail["code"] == "FINANCIAL_SOURCE_OWNED"
    await db.rollback()
    await verify_posted(db, args, ids)


@pytest.mark.asyncio
async def test_registry_blocks_stale_claim_status(registry_session):
    db = registry_session
    args, ids = await seed(db)
    async with P.posting_transaction(db, **args) as owner:
        finish(owner, args["actor_id"])
    await db.commit()
    # Simulate legacy status corruption in synthetic fixture, not real data.
    claim = await db.get(ReimbursementClaim, ids[3]); claim.status = "SUBMITTED"
    await db.commit()
    with pytest.raises(HTTPException) as error:
        await ReimbursementService(db, company_id=args["company_id"], actor_id=args["actor_id"]).approve_claim(str(ids[3]))
    assert error.value.detail["code"] == "FINANCIAL_SOURCE_OWNED"
    await db.rollback()
    assert (await db.get(ReimbursementClaim, ids[3], populate_existing=True)).status == "SUBMITTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_missing_or_wrong_tenant_rejected(registry_session, missing):
    db = registry_session
    args, ids = await seed(db)
    service = ReimbursementService(db, company_id=None if missing else uuid.uuid4(), actor_id=args["actor_id"])
    with pytest.raises(HTTPException if missing else ValueError) as error:
        await service.reject_claim(str(ids[3]))
    if missing:
        assert error.value.status_code == 403
    await db.rollback()
    assert (await db.get(ReimbursementClaim, ids[3], populate_existing=True)).status == "APPROVED"


@pytest.mark.asyncio
async def test_unregistered_claim_can_be_approved(registry_session):
    db = registry_session
    args, ids = await seed(db)
    row = await db.get(ReimbursementClaim, ids[3]); row.status = "SUBMITTED"
    await db.commit()
    result = await ReimbursementService(db, company_id=args["company_id"], actor_id=args["actor_id"]).approve_claim(str(ids[3]))
    assert result["status"] == "PAYROLL_APPROVED"
