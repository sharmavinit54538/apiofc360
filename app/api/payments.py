"""Deprecated transport adapters. All writes and authorization use the billing API."""
from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import billing
from app.db.database import get_db_session
from app.middleware.auth import get_current_user_claims
from app.schemas.billing_schemas import CheckoutOrderRequest
from app.schemas.payment_schemas import CreateOrderPayload

router = APIRouter(prefix="/payments", tags=["Legacy payments"], deprecated=True)


@router.get("/plans")
async def get_plans(session: AsyncSession = Depends(get_db_session)):
    result = await billing.list_billing_plans(session, None)
    return {"success": True, "data": result.data["plans"], "message": result.message}



router.add_api_route("/verify", billing.verify_billing_payment, methods=["POST"])
router.add_api_route("/webhook", billing.receive_razorpay_webhook, methods=["POST"])


@router.post("/create-order")
async def create_order(
    payload: CreateOrderPayload,
    request: Request,
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    fields = payload.model_dump(exclude={"employees", "plan_name"})
    fields["employee_count"] = payload.resolved_employee_count
    result = await billing.create_billing_checkout_order(
        CheckoutOrderRequest(**fields), request, claims, session, idempotency_key)
    data = result.data
    data.update(transaction_id=data["payment_id"], total_amount=data["final_amount"],
                gst_amount=data["tax_amount"], base_amount=data["pricing"]["base_amount"])
    return result


@router.get("/history")
async def get_payment_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    claims: dict = Depends(get_current_user_claims),
    session: AsyncSession = Depends(get_db_session),
):
    response = await billing.list_billing_payments(page_size, (page - 1) * page_size, None, claims, session)
    data = response.data
    data.update(page=page, page_size=page_size, pages=(data["total"] + page_size - 1) // page_size,
                transactions=data["items"])
    return response


router.add_api_route("/{payment_id}", billing.get_billing_payment_detail, methods=["GET"])
