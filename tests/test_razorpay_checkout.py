"""Offline checkout tests. No provider or database connections."""
import hashlib
import hmac
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr

from app.api import payments
from app.core.config import settings
from app.core.exceptions import AppException
from app.schemas.payment_schemas import CreateOrderPayload, VerifyPaymentPayload


@pytest.fixture
def checkout(monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_offline123")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", SecretStr("offline_checkout_secret"))
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", SecretStr("offline_webhook_secret"))
    monkeypatch.setattr(settings, "RAZORPAY_MODE", "test")
    plan = SimpleNamespace(
        plan_id="starter", plan_code="starter_hr", name="Starter HR", is_custom=False,
        base_monthly_price=2499, per_employee_monthly_price=39, included_employees=50,
        min_employees=1, max_employees=100000, currency="INR", yearly_discount_percent=20,
        tax_rate_percent=18, is_active=True, features=[], description="", is_popular=False,
    )
    company = payments.Company(id=uuid.uuid4(), name="Example", hr_settings={})
    claims = {"company_id": str(company.id), "role": "org_owner", "sub": str(uuid.uuid4())}
    gateway = payments.razorpay_service
    monkeypatch.setattr(gateway, "resolve_plan", AsyncMock(return_value=plan))

    async def create(**kwargs):
        return dict(id="order_123", amount=kwargs["amount_paise"], currency="INR", receipt=kwargs["receipt"])

    monkeypatch.setattr(gateway, "create_order_async", AsyncMock(side_effect=create))
    monkeypatch.setattr(gateway, "fetch_payment_async", AsyncMock(return_value={}))
    session = Mock(commit=AsyncMock(), refresh=AsyncMock(), execute=AsyncMock())
    session.execute.return_value = row(company)
    return session, company, claims, gateway, plan


def row(value):
    return Mock(scalar_one_or_none=Mock(return_value=value))


def test_pricing(checkout):
    _, _, _, gateway, plan = checkout
    assert gateway.calculate_pricing(plan, employee_count=50).amount_paise == 294882
    annual = gateway.calculate_pricing(plan, employee_count=60, billing_cycle="annual")
    assert annual.amount_paise == 3272659
    assert annual.discount_amount * 100 == 693360
    assert annual.tax_amount * 100 == 499219


@pytest.mark.asyncio
async def test_reject_before_opening_gateway(checkout):
    db, _, claims, gateway, plan = checkout
    payload = CreateOrderPayload(plan_id="starter", expected_amount_paise=100)
    with pytest.raises(AppException) as exc:
        await payments.create_order(payload, claims, db)
    assert exc.value.status_code == 409
    plan.is_custom = True
    with pytest.raises(AppException) as exc:
        await payments.create_order(payload, claims, db)
    assert exc.value.status_code == 400
    with pytest.raises(AppException) as exc:
        await payments.create_order(payload, {**claims, "role": "employee"}, db)
    assert exc.value.status_code == 403
    gateway.create_order_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_verify_and_webhook_credit_once(checkout):
    db, company, claims, gateway, _ = checkout
    payload = CreateOrderPayload(plan_id="starter", billing_cycle="yearly", employee_count=60,
                                 expected_amount_paise=3272659)
    db.execute.side_effect = [row(company), row(None)]
    result = await payments.create_order(payload, claims, db, "checkout-1")
    txn = db.add.call_args.args[0]
    assert result.data.amount_paise == 3272659
    assert result.data.key_id.startswith("rzp_test_")
    assert "offline_checkout_secret" not in result.model_dump_json()
    db.execute.side_effect = [row(company), row(txn)]
    replay = await payments.create_order(payload, claims, db, "checkout-1")
    assert replay.data.order_id == result.data.order_id
    gateway.create_order_async.assert_awaited_once()

    callback = VerifyPaymentPayload(razorpay_order_id="order_123", razorpay_payment_id="pay_123",
                                    razorpay_signature="invalid_signature")
    db.execute.side_effect = [row(txn)]
    with pytest.raises(AppException):
        await payments.verify_payment(callback, claims, db)
    gateway.fetch_payment_async.assert_not_awaited()
    callback.razorpay_signature = hmac.new(b"offline_checkout_secret", b"order_123|pay_123", hashlib.sha256).hexdigest()
    payment = dict(id="pay_123", order_id="order_123", currency="INR", status="captured", captured=True, amount=3272659)
    for invalid in ({}, {**payment, "amount": 100}, {**payment, "status": "authorized", "captured": False}):
        gateway.fetch_payment_async.return_value = invalid
        db.execute.side_effect = [row(txn), row(None)]
        pending = await payments.verify_payment(callback, claims, db)
        assert pending.data["status"] == "PENDING"
        assert company.hr_settings == {}

    gateway.fetch_payment_async.return_value = payment
    db.execute.side_effect = [row(txn), row(None), row(company), row(None)]
    verified = await payments.verify_payment(callback, claims, db)
    assert verified.data["status"] == "CAPTURED"
    billing = company.hr_settings["billing"]
    assert billing["subscription"]["total_seats"] == 60
    assert billing["subscription"]["billing_cycle"] == "yearly"
    assert billing["subscription"]["price"] == 32726.59

    body = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": payment}}}).encode()
    signature = hmac.new(b"offline_webhook_secret", body, hashlib.sha256).hexdigest()
    db.execute.side_effect = [row(txn), row(None)]
    await payments.handle_razorpay_webhook(Mock(body=AsyncMock(return_value=body)), db, signature)
    assert len(company.hr_settings["billing"]["invoices"]) == 1
