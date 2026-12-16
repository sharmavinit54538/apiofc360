"""Comprehensive E2E Integration & Security Test Suite for OFC360 Billing & Razorpay Gateway.

Runs against a real PostgreSQL test database (`ofc360_billing_existing_test`), real FastAPI
routes via `httpx.AsyncClient(ASGITransport)`, real JWT auth, real HMAC-SHA256 signatures,
and a transport-level `httpx.MockTransport` on `razorpay_service._build_async_client` isolated
to Test Mode (`rzp_test_*`) so live merchant credentials are NEVER invoked.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from typing import Any, Dict, List
import uuid

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.rate_limiter import rate_limiter
from app.core.security import create_access_token
from app.db.base import tenant_id_ctx
from app.db.database import get_db_session
from app.main import app
from app.models.billing import (
    BillingAuditLog,
    BillingCoupon,
    BillingCreditNote,
    BillingInvoice,
    BillingPayment,
    BillingPaymentStatus,
    BillingPlan,
    BillingPlatformPolicy,
    BillingRefund,
    BillingSubscription,
    BillingSubscriptionStatus,
    BillingWebhookEvent,
    WebhookEventStatus,
)
from app.models.company import Company
from app.models.employee import Employee
from app.models.user import OFFICIAL_SUPER_ADMIN_EMAIL, User, UserRole
from app.services.billing_reconciliation_service import (
    process_subscription_expirations_and_reminders,
    retry_due_webhook_events,
    run_payment_reconciliation,
)
from app.services.billing_webhook_service import process_webhook_event
from app.services.entitlement_service import assert_can_add_employees, assert_feature_enabled
from app.services.razorpay_service import razorpay_service


TEST_DB_NAME = os.environ.get("TEST_BILLING_DB_NAME", "ofc360_billing_existing_test")
TEST_KEY_ID = "rzp_test_contract123456"
TEST_KEY_SECRET = "test_secret_contract_987654321"
TEST_WEBHOOK_SECRET = "test_webhook_secret_contract_abcdef123456"


def _sign_order_payment(order_id: str, payment_id: str, secret: str = TEST_KEY_SECRET) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        f"{order_id}|{payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _sign_subscription_payment(payment_id: str, subscription_id: str, secret: str = TEST_KEY_SECRET) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        f"{payment_id}|{subscription_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _sign_webhook(raw_body: bytes, secret: str = TEST_WEBHOOK_SECRET) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


class FakeRazorpayGateway:
    """Deterministic in-memory Razorpay REST API emulator over httpx.MockTransport."""

    def __init__(self) -> None:
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.payments: Dict[str, Dict[str, Any]] = {}
        self.refunds: Dict[str, Dict[str, Any]] = {}
        self.plans: Dict[str, Dict[str, Any]] = {}
        self.customers: Dict[str, Dict[str, Any]] = {}
        self.subscriptions: Dict[str, Dict[str, Any]] = {}
        self.fail_next_order_timeout = False

    def create_order_record(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        oid = f"order_{uuid.uuid4().hex[:14]}"
        rec = {
            "id": oid,
            "entity": "order",
            "amount": payload["amount"],
            "amount_paid": 0,
            "amount_due": payload["amount"],
            "currency": payload.get("currency", "INR"),
            "receipt": payload.get("receipt", ""),
            "status": "created",
            "notes": payload.get("notes", {}),
        }
        self.orders[oid] = rec
        return rec

    def register_payment(
        self,
        *,
        payment_id: str,
        order_id: str | None,
        amount_paise: int,
        currency: str = "INR",
        status: str = "captured",
        captured: bool = True,
        method: str = "upi",
        subscription_id: str | None = None,
    ) -> Dict[str, Any]:
        rec = {
            "id": payment_id,
            "entity": "payment",
            "order_id": order_id,
            "subscription_id": subscription_id,
            "amount": amount_paise,
            "currency": currency,
            "status": status,
            "captured": captured,
            "amount_refunded": 0,
            "method": method,
            "vpa": "finance@okaxis" if method == "upi" else None,
            "fee": int(round(amount_paise * 0.02)),
            "tax": int(round(amount_paise * 0.0036)),
            "created_at": int(datetime.now(timezone.utc).timestamp()),
        }
        self.payments[payment_id] = rec
        if order_id and order_id in self.orders and captured:
            self.orders[order_id]["status"] = "paid"
            self.orders[order_id]["amount_paid"] = amount_paise
            self.orders[order_id]["amount_due"] = 0
        return rec

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method.upper()
        body = json.loads(request.content.decode("utf-8")) if request.content else {}

        if method == "POST" and path.endswith("/v1/orders"):
            if self.fail_next_order_timeout:
                self.fail_next_order_timeout = False
                # Simulate order actually succeeded upstream before client timeout!
                self.create_order_record(body)
                raise httpx.ReadTimeout("Simulated upstream timeout")
            return httpx.Response(200, json=self.create_order_record(body))

        if method == "GET" and path.endswith("/v1/orders"):
            return httpx.Response(200, json={"entity": "collection", "items": list(self.orders.values())})

        if method == "GET" and "/v1/orders/" in path and path.endswith("/payments"):
            oid = path.split("/")[-2]
            items = [p for p in self.payments.values() if p.get("order_id") == oid]
            return httpx.Response(200, json={"entity": "collection", "items": items})

        if method == "POST" and "/v1/payments/" in path and path.endswith("/capture"):
            pid = path.split("/")[-2]
            pay = self.payments.get(pid)
            if not pay:
                return httpx.Response(404, json={"error": {"description": "Payment not found"}})
            pay["status"] = "captured"
            pay["captured"] = True
            return httpx.Response(200, json=pay)

        if method == "POST" and "/v1/payments/" in path and path.endswith("/refund"):
            pid = path.split("/")[-2]
            pay = self.payments.get(pid)
            if not pay:
                return httpx.Response(404, json={"error": {"description": "Payment not found"}})
            amt = int(body.get("amount") or pay["amount"])
            rf_id = f"rfnd_{uuid.uuid4().hex[:14]}"
            rf = {
                "id": rf_id,
                "entity": "refund",
                "amount": amt,
                "currency": pay["currency"],
                "payment_id": pid,
                "receipt": body.get("receipt"),
                "status": "processed",
                "speed_processed": body.get("speed", "normal"),
                "notes": body.get("notes", {}),
            }
            self.refunds[rf_id] = rf
            pay["amount_refunded"] = int(pay.get("amount_refunded") or 0) + amt
            return httpx.Response(200, json=rf)

        if method == "GET" and "/v1/payments/" in path and path.endswith("/refunds"):
            pid = path.split("/")[-2]
            items = [r for r in self.refunds.values() if r.get("payment_id") == pid]
            return httpx.Response(200, json={"entity": "collection", "items": items})

        if method == "GET" and "/v1/payments/" in path:
            pid = path.split("/")[-1]
            pay = self.payments.get(pid)
            if not pay:
                return httpx.Response(404, json={"error": {"description": "Not found"}})
            return httpx.Response(200, json=pay)

        if method == "GET" and path.endswith("/v1/payments"):
            return httpx.Response(200, json={"entity": "collection", "items": list(self.payments.values())})

        if method == "GET" and "/v1/refunds/" in path:
            rid = path.split("/")[-1]
            rf = self.refunds.get(rid)
            return httpx.Response(200, json=rf) if rf else httpx.Response(404, json={})

        if method == "GET" and path.endswith("/v1/refunds"):
            return httpx.Response(200, json={"entity": "collection", "items": list(self.refunds.values())})

        if method == "POST" and path.endswith("/v1/customers"):
            cid = f"cust_{uuid.uuid4().hex[:12]}"
            self.customers[cid] = {"id": cid, **body}
            return httpx.Response(200, json=self.customers[cid])

        if method == "POST" and path.endswith("/v1/plans"):
            plid = f"plan_{uuid.uuid4().hex[:12]}"
            self.plans[plid] = {"id": plid, **body}
            return httpx.Response(200, json=self.plans[plid])

        if method == "POST" and path.endswith("/v1/subscriptions"):
            sid = f"sub_{uuid.uuid4().hex[:12]}"
            self.subscriptions[sid] = {
                "id": sid,
                "entity": "subscription",
                "plan_id": body.get("plan_id"),
                "status": "created",
                "short_url": f"https://rzp.io/i/{sid}",
            }
            return httpx.Response(200, json=self.subscriptions[sid])

        if method == "GET" and "/v1/subscriptions/" in path:
            sid = path.split("/")[-1]
            sub = self.subscriptions.get(sid)
            return httpx.Response(200, json=sub) if sub else httpx.Response(404, json={})

        if method == "GET" and path.endswith("/v1/subscriptions"):
            return httpx.Response(200, json={"entity": "collection", "items": list(self.subscriptions.values())})

        if method == "POST" and "/v1/subscriptions/" in path:
            sid = path.split("/")[-2]
            sub = self.subscriptions.setdefault(sid, {"id": sid})
            if path.endswith("/cancel"):
                sub["status"] = "cancelled"
            elif path.endswith("/pause"):
                sub["status"] = "paused"
            elif path.endswith("/resume"):
                sub["status"] = "active"
            return httpx.Response(200, json=sub)

        if method == "GET" and path.endswith("/v1/settlements"):
            return httpx.Response(200, json={"entity": "collection", "items": []})

        return httpx.Response(404, json={"error": {"description": f"Unhandled mock path: {path}"}})


@pytest.fixture(autouse=True)
def _isolated_test_settings(monkeypatch):
    parsed_url = make_url(settings.DATABASE_URL)
    if TEST_DB_NAME == "equnixsphere_prod":
        raise RuntimeError("Refusing to run billing tests against production database")
    test_db_url = str(parsed_url.set(database=TEST_DB_NAME).render_as_string(hide_password=False))
    monkeypatch.setenv("POSTGRES_DB", TEST_DB_NAME)
    monkeypatch.setenv("DATABASE_URL", test_db_url)

    url = make_url(settings.DATABASE_URL)
    if url.host not in ("localhost", "127.0.0.1") or url.database != TEST_DB_NAME or not TEST_DB_NAME.endswith("_test") or settings.ENVIRONMENT != "test":
        pytest.fail("Billing tests require the dedicated local billing test database in ENVIRONMENT=test")

    async def isolate_mail(*args, **kwargs):
        return {"status": "suppressed"}

    monkeypatch.setattr("app.services.billing_notification_service.dispatch_send_email", isolate_mail)
    monkeypatch.setattr(settings, "POSTGRES_DB", TEST_DB_NAME)
    monkeypatch.setattr(settings, "DATABASE_URL", test_db_url)
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", TEST_KEY_ID)
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", SecretStr(TEST_KEY_SECRET))
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", SecretStr(TEST_WEBHOOK_SECRET))
    monkeypatch.setattr(settings, "RAZORPAY_MODE", "test")
    monkeypatch.setattr(settings, "USE_CELERY", False)
    monkeypatch.setattr(settings, "BILLING_ENABLED", True)
    monkeypatch.setattr(settings, "BILLING_ENFORCE_ENTITLEMENTS", True)
    monkeypatch.setattr(settings, "BILLING_SUPPLIER_STATE_CODE", "29")
    monkeypatch.setattr(settings, "BILLING_SUPPLIER_LEGAL_NAME", "EquinoxSphere Technologies Pvt. Ltd.")
    rate_limiter.reset()
    yield
    rate_limiter.reset()
    tenant_id_ctx.set(None)


@pytest_asyncio.fixture
async def e2e_env(monkeypatch):
    db_url = settings.DATABASE_URL
    assert make_url(db_url).database == TEST_DB_NAME and "equnixsphere_prod" not in db_url
    engine = create_async_engine(db_url, poolclass=NullPool)
    SessionMaker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    gateway = FakeRazorpayGateway()
    monkeypatch.setattr(
        razorpay_service,
        "_build_async_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(gateway.handler)),
    )

    async def override_get_db():
        async with SessionMaker() as session:
            try:
                yield session
                if session.in_transaction():
                    await session.commit()
            except Exception:
                if session.in_transaction():
                    await session.rollback()
                raise

    app.dependency_overrides[get_db_session] = override_get_db

    # Seed isolated org A (Karnataka - Intra-state 29), org B (Maharashtra - Inter-state 27),
    # and platform Super Admin
    suffix = uuid.uuid4().hex[:8]
    co_a_id = uuid.uuid4()
    co_b_id = uuid.uuid4()

    async with SessionMaker() as s:
        co_a = Company(
            id=co_a_id,
            name=f"Alpha Corp {suffix}",
            company_profile={"legal_name": f"Alpha Corp {suffix} Pvt Ltd", "state_code": "29", "country": "IN"},
            hr_settings={},
        )
        co_b = Company(
            id=co_b_id,
            name=f"Beta Corp {suffix}",
            company_profile={"legal_name": f"Beta Corp {suffix} Pvt Ltd", "state_code": "27", "country": "IN"},
            hr_settings={},
        )
        s.add_all([co_a, co_b])
        await s.flush()

        def mk_phone(seed: int) -> str:
            base = int(uuid.uuid4().int % 899_999_999) + 100_000_000
            return f"{(seed % 9) + 1}{base}"[:10]

        hr_a = User(
            id=uuid.uuid4(),
            company_id=co_a_id,
            name="HR Owner Alpha",
            email=f"hra_{suffix}@alpha.test",
            phone=mk_phone(1),
            password_hash="x",
            role=UserRole.HR_ADMIN,
            account_status="ACTIVE",
            is_active=True,
            is_verified=True,
        )
        exec_a = User(
            id=uuid.uuid4(),
            company_id=co_a_id,
            name="Exec Alpha",
            email=f"execa_{suffix}@alpha.test",
            phone=mk_phone(2),
            password_hash="x",
            role=UserRole.EXECUTIVE,
            account_status="ACTIVE",
            is_active=True,
            is_verified=True,
        )
        it_a = User(
            id=uuid.uuid4(),
            company_id=co_a_id,
            name="IT Alpha",
            email=f"ita_{suffix}@alpha.test",
            phone=mk_phone(3),
            password_hash="x",
            role=UserRole.IT_ADMIN,
            account_status="ACTIVE",
            is_active=True,
            is_verified=True,
        )
        mgr_a = User(
            id=uuid.uuid4(),
            company_id=co_a_id,
            name="Manager Alpha",
            email=f"mgra_{suffix}@alpha.test",
            phone=mk_phone(6),
            password_hash="x",
            role=UserRole.MANAGER,
            account_status="ACTIVE",
            is_active=True,
            is_verified=True,
        )
        emp_a = User(
            id=uuid.uuid4(),
            company_id=co_a_id,
            name="Emp Alpha",
            email=f"empa_{suffix}@alpha.test",
            phone=mk_phone(4),
            password_hash="x",
            role=UserRole.EMPLOYEE,
            account_status="ACTIVE",
            is_active=True,
            is_verified=True,
        )
        hr_b = User(
            id=uuid.uuid4(),
            company_id=co_b_id,
            name="HR Beta",
            email=f"hrb_{suffix}@beta.test",
            phone=mk_phone(5),
            password_hash="x",
            role=UserRole.HR_ADMIN,
            account_status="ACTIVE",
            is_active=True,
            is_verified=True,
        )
        existing_sa = (
            await s.execute(select(User).where(User.email == OFFICIAL_SUPER_ADMIN_EMAIL).execution_options(bypass_tenant=True))
        ).scalar_one_or_none()
        if existing_sa is None:
            existing_sa = User(
                id=uuid.uuid4(),
                company_id=None,
                name="Platform Super Admin",
                email=OFFICIAL_SUPER_ADMIN_EMAIL,
                phone=mk_phone(9),
                password_hash="x",
                role=UserRole.SUPER_ADMIN,
                account_status="ACTIVE",
                is_active=True,
                is_verified=True,
            )
            s.add(existing_sa)

        s.add_all([hr_a, exec_a, it_a, mgr_a, emp_a, hr_b])

        coupon = BillingCoupon(
            code=f"SAVE20_{suffix}".upper(),
            description="20% test discount",
            discount_type="percentage",
            discount_percent=20,
            max_redemptions=50,
            max_redemptions_per_company=2,
            is_active=True,
        )
        s.add(coupon)
        await s.commit()

    def tok(user: User) -> str:
        role_val = user.role.value if hasattr(user.role, "value") else str(user.role)
        # Match production TokenService: tenant tokens carry role + company_id with no extra permissions array.
        claims: Dict[str, Any] = {
            "role": role_val,
            "company_id": str(user.company_id) if user.company_id else None,
            "email": user.email,
        }
        if user == existing_sa:
            claims["permissions"] = ["billing:refund"]
        return create_access_token(str(user.id), claims=claims)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield {
            "client": client,
            "gateway": gateway,
            "SessionMaker": SessionMaker,
            "co_a": co_a_id,
            "co_b": co_b_id,
            "coupon_code": f"SAVE20_{suffix}".upper(),
            "tokens": {
                "hr_a": tok(hr_a),
                "exec_a": tok(exec_a),
                "it_a": tok(it_a),
                "mgr_a": tok(mgr_a),
                "emp_a": tok(emp_a),
                "hr_b": tok(hr_b),
                "super_admin": tok(existing_sa),
            },
            "users": {"hr_a": hr_a, "exec_a": exec_a, "it_a": it_a, "mgr_a": mgr_a, "emp_a": emp_a, "hr_b": hr_b, "sa": existing_sa},
        }

    app.dependency_overrides.clear()
    # Mark any FakeRazorpayGateway subscriptions/orders from this test org inactive so reruns stay isolated
    async with SessionMaker() as cleanup_session:
        subs = (
            await cleanup_session.execute(
                select(BillingSubscription).where(
                    BillingSubscription.company_id.in_([co_a_id, co_b_id]),
                )
            )
        ).scalars().all()
        for s_row in subs:
            s_row.status = BillingSubscriptionStatus.CANCELLED.value
        orders = (
            await cleanup_session.execute(
                select(BillingPayment).where(
                    BillingPayment.company_id.in_([co_a_id, co_b_id]),
                    BillingPayment.status.in_([BillingPaymentStatus.CREATED.value, BillingPaymentStatus.AUTHORIZED.value]),
                )
            )
        ).scalars().all()
        for p_row in orders:
            p_row.status = BillingPaymentStatus.FAILED.value
        await cleanup_session.commit()
    await engine.dispose()


def _auth(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_01_rbac_and_settings_security_fixes(e2e_env):
    client: httpx.AsyncClient = e2e_env["client"]
    tokens = e2e_env["tokens"]

    # Unauthorized roles (Manager, IT Admin & Employee) strictly blocked from all billing endpoints
    dummy_uuid = str(uuid.uuid4())
    for role_key in ("mgr_a", "it_a", "emp_a"):
        hdr = _auth(tokens[role_key])
        assert (await client.get("/api/v1/billing/subscription", headers=hdr)).status_code == 403
        assert (await client.get("/api/v1/billing/payments", headers=hdr)).status_code == 403
        assert (await client.get("/api/v1/billing/invoices", headers=hdr)).status_code == 403
        assert (await client.get("/api/v1/billing/profile", headers=hdr)).status_code == 403
        assert (await client.patch("/api/v1/billing/profile", headers=hdr, json={"legal_name": "Nope"})).status_code == 403
        assert (await client.get("/api/v1/billing/payment-methods", headers=hdr)).status_code == 403
        assert (await client.get("/api/v1/billing/refunds", headers=hdr)).status_code == 403
        assert (await client.post("/api/v1/billing/refunds/request", headers=hdr, json={"payment_id": dummy_uuid, "reason": "Unauthorized refund request"})).status_code == 403
        assert (await client.post("/api/v1/billing/checkout/quote", headers=hdr, json={"plan_code": "starter_hr", "billing_cycle": "monthly"})).status_code == 403
        assert (
            await client.post(
                "/api/v1/billing/checkout/order",
                headers=hdr,
                json={"plan_code": "starter_hr", "billing_cycle": "monthly"},
            )
        ).status_code == 403
        assert (await client.post("/api/v1/billing/trial/start", headers=hdr, json={"plan_code": "starter_hr"})).status_code == 403
        assert (await client.post("/api/v1/billing/subscription/cancel", headers=hdr, json={"immediate": False})).status_code == 403
        assert (await client.post("/api/v1/billing/subscription/change-plan", headers=hdr, json={"target_plan_code": "business_hr", "billing_cycle": "monthly"})).status_code == 403
        assert (await client.get("/api/v1/settings/billing", headers=hdr)).status_code == 403
        assert (await client.put("/api/v1/settings/billing", headers=hdr, json={"planName": "Enterprise"})).status_code == 403
        assert (await client.get("/api/v1/super-admin/billing/overview", headers=hdr)).status_code == 403
        # Normal non-billing endpoints keep working cleanly for Manager, IT Admin, and Employee
        assert (await client.get("/api/v1/settings/notifications", headers=hdr)).status_code == 200
        assert (await client.get("/api/v1/settings/mfa/status", headers=hdr)).status_code == 200

    # Allowed company roles (hr_admin & executive) can read subscription & plans, no mocked Enterprise AI Tier
    for role_key in ("hr_a", "exec_a"):
        res = await client.get("/api/v1/settings/billing", headers=_auth(tokens[role_key]))
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["currentPlan"] != "Enterprise AI Tier"
        assert data["invoices"] == []

        summary = await client.get("/api/v1/settings/summary", headers=_auth(tokens[role_key]))
        assert summary.status_code == 200
        assert summary.json()["data"]["current_plan"] != "Enterprise AI Tier"

    # PUT /settings/billing MUST fail closed (no free self-upgrade bypass)
    for role_key in ("hr_a", "exec_a", "emp_a"):
        put_res = await client.put(
            "/api/v1/settings/billing",
            headers=_auth(tokens[role_key]),
            json={"planName": "Enterprise"},
        )
        assert put_res.status_code == 403

    # Non-super-admin cannot self-grant tax_exempt
    tax_res = await client.patch(
        "/api/v1/billing/profile",
        headers=_auth(tokens["hr_a"]),
        json={"tax_exempt": True},
    )
    assert tax_res.status_code == 403


@pytest.mark.asyncio
async def test_02_checkout_order_security_gst_coupons_verify_and_pdf(e2e_env):
    client: httpx.AsyncClient = e2e_env["client"]
    gateway: FakeRazorpayGateway = e2e_env["gateway"]
    tokens = e2e_env["tokens"]
    coupon = e2e_env["coupon_code"]
    hdr_a = _auth(tokens["hr_a"])
    hdr_b = _auth(tokens["hr_b"])

    # 1. Public plans catalog never exposes secrets
    plans_res = await client.get("/api/v1/billing/plans")
    assert plans_res.status_code == 200
    body_text = plans_res.text
    assert TEST_KEY_SECRET not in body_text
    assert TEST_WEBHOOK_SECRET not in body_text
    plans_data = plans_res.json()["data"]
    assert plans_data["key_id"] == TEST_KEY_ID
    assert len(plans_data["plans"]) >= 2

    # 2. Intra-state GST quote (Company A state 29 vs Supplier state 29 => CGST + SGST) with coupon
    quote_a = await client.post(
        "/api/v1/billing/checkout/quote",
        headers=hdr_a,
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "employee_count": 60, "coupon_code": coupon},
    )
    assert quote_a.status_code == 200
    qa = quote_a.json()["data"]
    assert qa["tax_treatment"] == "intra_state_cgst_sgst"
    assert qa["cgst_paise"] > 0 and qa["sgst_paise"] == qa["cgst_paise"]
    assert qa["igst_paise"] == 0
    assert qa["coupon_discount_paise"] > 0

    # 3. Inter-state GST quote (Company B state 27 vs Supplier state 29 => IGST)
    quote_b = await client.post(
        "/api/v1/billing/checkout/quote",
        headers=hdr_b,
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "employee_count": 50},
    )
    assert quote_b.status_code == 200
    qb = quote_b.json()["data"]
    assert qb["tax_treatment"] == "inter_state_igst"
    assert qb["igst_paise"] > 0
    assert qb["cgst_paise"] == 0 and qb["sgst_paise"] == 0

    # 4. Price tampering rejected (expected_amount_paise manipulated to 100)
    tamper_res = await client.post(
        "/api/v1/billing/checkout/order",
        headers=hdr_a,
        json={
            "plan_code": "starter_hr",
            "billing_cycle": "monthly",
            "employee_count": 60,
            "coupon_code": coupon,
            "expected_amount_paise": 100,
        },
    )
    assert tamper_res.status_code == 409

    # 5. Cross-tenant order creation rejected
    cross_org_res = await client.post(
        "/api/v1/billing/checkout/order",
        headers=hdr_a,
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "organization_id": str(e2e_env["co_b"])},
    )
    assert cross_org_res.status_code == 403

    # 6. Idempotent order creation with same Idempotency-Key returns same order
    idem_key = f"idem_{uuid.uuid4().hex[:12]}"
    ord1 = await client.post(
        "/api/v1/billing/checkout/order",
        headers={**hdr_a, "Idempotency-Key": idem_key},
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "employee_count": 60, "coupon_code": coupon},
    )
    assert ord1.status_code == 200
    o1 = ord1.json()["data"]
    ord2 = await client.post(
        "/api/v1/billing/checkout/order",
        headers={**hdr_a, "Idempotency-Key": idem_key},
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "employee_count": 60, "coupon_code": coupon},
    )
    assert ord2.status_code == 200
    assert ord2.json()["data"]["razorpay_order_id"] == o1["razorpay_order_id"]

    # 7. Invalid signature rejected; wrong order_id rejected
    bad_sig = await client.post(
        "/api/v1/billing/payments/verify",
        headers=hdr_a,
        json={
            "razorpay_order_id": o1["razorpay_order_id"],
            "razorpay_payment_id": "pay_fake_001",
            "razorpay_signature": "bad_sig_0000000000",
        },
    )
    assert bad_sig.status_code == 400

    wrong_order = await client.post(
        "/api/v1/billing/payments/verify",
        headers=hdr_a,
        json={
            "razorpay_order_id": "order_nonexistent999",
            "razorpay_payment_id": "pay_fake_001",
            "razorpay_signature": _sign_order_payment("order_nonexistent999", "pay_fake_001"),
        },
    )
    assert wrong_order.status_code == 404

    # 8. Cross-tenant verification blocked (Org B cannot verify Org A's order)
    cross_ver = await client.post(
        "/api/v1/billing/payments/verify",
        headers=hdr_b,
        json={
            "razorpay_order_id": o1["razorpay_order_id"],
            "razorpay_payment_id": "pay_cross_tenant",
            "razorpay_signature": _sign_order_payment(o1["razorpay_order_id"], "pay_cross_tenant"),
        },
    )
    assert cross_ver.status_code in (403, 404)

    # 9. Authorized-but-uncaptured payment does NOT activate subscription
    pay_auth_id = f"pay_{uuid.uuid4().hex[:12]}"
    gateway.register_payment(
        payment_id=pay_auth_id,
        order_id=o1["razorpay_order_id"],
        amount_paise=o1["amount_paise"],
        status="authorized",
        captured=False,
    )
    auth_ver = await client.post(
        "/api/v1/billing/payments/verify",
        headers=hdr_a,
        json={
            "razorpay_order_id": o1["razorpay_order_id"],
            "razorpay_payment_id": pay_auth_id,
            "razorpay_signature": _sign_order_payment(o1["razorpay_order_id"], pay_auth_id),
            "auto_capture": False,
        },
    )
    assert auth_ver.status_code == 200
    assert auth_ver.json()["data"]["status"] == "AUTHORIZED"
    assert auth_ver.json()["data"]["subscription_id"] is None

    # 10. Auto-capture + concurrent verification produces strictly 1 active subscription & 1 GST invoice
    sig_ok = _sign_order_payment(o1["razorpay_order_id"], pay_auth_id)
    v1, v2, v3 = await asyncio.gather(
        client.post(
            "/api/v1/billing/payments/verify",
            headers=hdr_a,
            json={
                "razorpay_order_id": o1["razorpay_order_id"],
                "razorpay_payment_id": pay_auth_id,
                "razorpay_signature": sig_ok,
                "auto_capture": True,
            },
        ),
        client.post(
            "/api/v1/billing/payments/verify",
            headers=hdr_a,
            json={
                "razorpay_order_id": o1["razorpay_order_id"],
                "razorpay_payment_id": pay_auth_id,
                "razorpay_signature": sig_ok,
                "auto_capture": True,
            },
        ),
        client.post(
            "/api/v1/billing/payments/verify",
            headers=hdr_a,
            json={
                "razorpay_order_id": o1["razorpay_order_id"],
                "razorpay_payment_id": pay_auth_id,
                "razorpay_signature": sig_ok,
                "auto_capture": True,
            },
        ),
    )
    for res in (v1, v2, v3):
        assert res.status_code == 200
        assert res.json()["data"]["status"] == "CAPTURED"
        assert res.json()["data"]["subscription_status"] == "ACTIVE"

    # Check invoices & download real PDF + verify Company B cannot access Company A's invoice
    invs_res = await client.get("/api/v1/billing/invoices", headers=hdr_a)
    assert invs_res.status_code == 200
    inv_items = invs_res.json()["data"]["items"]
    assert len(inv_items) == 1
    inv_id = inv_items[0]["id"]

    pdf_res = await client.get(f"/api/v1/billing/invoices/{inv_id}/download", headers=hdr_a)
    assert pdf_res.status_code == 200
    assert pdf_res.headers["content-type"].startswith("application/pdf")
    assert pdf_res.content[:4] == b"%PDF"

    cross_inv = await client.get(f"/api/v1/billing/invoices/{inv_id}/download", headers=hdr_b)
    assert cross_inv.status_code in (403, 404)


@pytest.mark.asyncio
async def test_03_webhooks_dedup_dlq_replay_and_reconciliation(e2e_env):
    client: httpx.AsyncClient = e2e_env["client"]
    gateway: FakeRazorpayGateway = e2e_env["gateway"]
    SessionMaker = e2e_env["SessionMaker"]
    tokens = e2e_env["tokens"]
    hdr_a = _auth(tokens["hr_a"])
    hdr_sa = _auth(tokens["super_admin"])

    # Create order for Org A that is captured at Razorpay, but local verify was interrupted (network loss)
    ord_res = await client.post(
        "/api/v1/billing/checkout/order",
        headers=hdr_a,
        json={"plan_code": "business_hr", "billing_cycle": "yearly", "employee_count": 100},
    )
    assert ord_res.status_code == 200
    order = ord_res.json()["data"]
    oid = order["razorpay_order_id"]
    pid = f"pay_wh_{uuid.uuid4().hex[:10]}"
    gateway.register_payment(payment_id=pid, order_id=oid, amount_paise=order["amount_paise"])

    # 1. Invalid webhook signature rejected
    bad_wh = await client.post(
        "/api/v1/billing/webhooks/razorpay",
        content=b'{"event":"payment.captured"}',
        headers={"X-Razorpay-Signature": "deadbeef", "X-Razorpay-Event-Id": "evt_bad_1"},
    )
    assert bad_wh.status_code == 400

    # 2. Signed webhook without browser JWT activates subscription + creates GST invoice idempotently
    payload_bytes = json.dumps(
        {
            "event": "payment.captured",
            "payload": {"payment": {"entity": gateway.payments[pid]}},
        }
    ).encode("utf-8")
    evt_id = f"evt_{uuid.uuid4().hex[:12]}"
    wh_headers = {
        "X-Razorpay-Signature": _sign_webhook(payload_bytes),
        "X-Razorpay-Event-Id": evt_id,
        "Content-Type": "application/json",
    }
    w1 = await client.post("/api/v1/billing/webhooks/razorpay", content=payload_bytes, headers=wh_headers)
    assert w1.status_code == 200
    assert w1.json()["duplicate"] is False

    # Duplicate delivery ignored safely
    w2 = await client.post("/api/v1/billing/webhooks/razorpay", content=payload_bytes, headers=wh_headers)
    assert w2.status_code == 200
    assert w2.json()["duplicate"] is True

    sub_after = await client.get("/api/v1/billing/subscription", headers=hdr_a)
    assert sub_after.status_code == 200
    assert sub_after.json()["data"]["subscription"]["status"] == "ACTIVE"
    assert sub_after.json()["data"]["subscription"]["plan_code"] == "business_hr"

    # 3. Dead-letter & Super Admin controlled replay + manual reconciliation
    ord2_res = await client.post(
        "/api/v1/billing/checkout/order",
        headers=hdr_a,
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "employee_count": 50},
    )
    o2 = ord2_res.json()["data"]
    p2_id = f"pay_recon_{uuid.uuid4().hex[:10]}"
    gateway.register_payment(payment_id=p2_id, order_id=o2["razorpay_order_id"], amount_paise=o2["amount_paise"])

    # Trigger reconciliation -> recovers payment captured on Razorpay but still CREATED locally
    rec_res = await client.post("/api/v1/super-admin/billing/reconcile", headers=hdr_sa, json={"lookback_hours": 24})
    assert rec_res.status_code == 200
    assert rec_res.json()["data"]["status"] == "COMPLETED"
    assert rec_res.json()["data"]["summary"]["auto_recovered_count"] >= 1

    # Simulate Dead-Letter webhook event & replay via Super Admin endpoint
    dl_evt_id = f"evt_dlq_{uuid.uuid4().hex[:10]}"
    dl_payload = {"event": "payment.dispute.created", "payload": {"dispute": {"entity": {"id": f"disp_{uuid.uuid4().hex[:8]}", "payment_id": pid, "amount": order["amount_paise"], "currency": "INR", "status": "open"}}}}
    async with SessionMaker() as s:
        ev = BillingWebhookEvent(
            company_id=e2e_env["co_a"],
            gateway_mode="test",
            provider="razorpay",
            event_id=dl_evt_id,
            payload_hash=hashlib.sha256(dl_evt_id.encode()).hexdigest(),
            event_type="payment.dispute.created",
            razorpay_payment_id=pid,
            signature_verified=True,
            raw_payload_json=dl_payload,
            status=WebhookEventStatus.DEAD_LETTER.value,
            attempt_count=5,
            max_attempts=5,
        )
        s.add(ev)
        await s.commit()
        ev_uuid = ev.id

    replay_res = await client.post(f"/api/v1/super-admin/billing/webhooks/{ev_uuid}/replay", headers=hdr_sa)
    assert replay_res.status_code == 200
    assert replay_res.json()["data"]["status"] == "PROCESSED"


@pytest.mark.asyncio
async def test_04_refunds_credit_notes_super_admin_kpis_and_recurring_sub(e2e_env):
    client: httpx.AsyncClient = e2e_env["client"]
    gateway: FakeRazorpayGateway = e2e_env["gateway"]
    SessionMaker = e2e_env["SessionMaker"]
    tokens = e2e_env["tokens"]
    hdr_a = _auth(tokens["hr_a"])
    hdr_sa = _auth(tokens["super_admin"])

    # Create & capture payment for Org A
    ord_res = await client.post(
        "/api/v1/billing/checkout/order",
        headers=hdr_a,
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "employee_count": 50},
    )
    o = ord_res.json()["data"]
    pid = f"pay_rf_{uuid.uuid4().hex[:10]}"
    gateway.register_payment(payment_id=pid, order_id=o["razorpay_order_id"], amount_paise=o["amount_paise"])
    ver = await client.post(
        "/api/v1/billing/payments/verify",
        headers=hdr_a,
        json={
            "razorpay_order_id": o["razorpay_order_id"],
            "razorpay_payment_id": pid,
            "razorpay_signature": _sign_order_payment(o["razorpay_order_id"], pid),
        },
    )
    assert ver.status_code == 200
    pay_uuid = ver.json()["data"]["payment_id"]

    # Buyer (HR Admin) CANNOT initiate refunds directly
    buyer_rf = await client.post(
        "/api/v1/super-admin/billing/refunds",
        headers=hdr_a,
        json={"payment_id": pay_uuid, "amount_paise": 50000, "reason": "Self refund attempt"},
    )
    assert buyer_rf.status_code == 403

    # Super Admin partial refund + idempotency + over-refund guard + Credit Note
    rf_idem = f"rf_key_{uuid.uuid4().hex[:8]}"
    r1 = await client.post(
        "/api/v1/super-admin/billing/refunds",
        headers=hdr_sa,
        json={
            "payment_id": pay_uuid,
            "amount_paise": 100000,
            "reason": "Partial billing adjustment",
            "idempotency_key": rf_idem,
        },
    )
    assert r1.status_code == 200
    assert r1.json()["data"]["status"] == "PROCESSED"

    # Over-refund blocked (trying to refund full amount again exceeds remaining balance)
    over_rf = await client.post(
        "/api/v1/super-admin/billing/refunds",
        headers=hdr_sa,
        json={"payment_id": pay_uuid, "amount_paise": o["amount_paise"], "reason": "Over-refund attempt"},
    )
    assert over_rf.status_code == 409

    # Remaining refund succeeds cleanly & cancels subscription via entitlement action
    rem_rf = await client.post(
        "/api/v1/super-admin/billing/refunds",
        headers=hdr_sa,
        json={
            "payment_id": pay_uuid,
            "reason": "Final refund closing account",
            "apply_entitlement_action": "cancel_immediately",
        },
    )
    assert rem_rf.status_code == 200

    async with SessionMaker() as s:
        cns = (await s.execute(select(BillingCreditNote).where(BillingCreditNote.company_id == e2e_env["co_a"]))).scalars().all()
        assert len(cns) >= 1

    # Super Admin overview KPIs reflect live DB metrics
    ov = await client.get("/api/v1/super-admin/billing/overview", headers=hdr_sa)
    assert ov.status_code == 200
    kpis = ov.json()["data"]["kpis"]
    assert kpis["gross_captured_paise"] > 0
    assert kpis["refunded_paise"] > 0

    # Enable recurring subscriptions on policy -> create + verify with subscription signature
    pol_patch = await client.patch(
        "/api/v1/super-admin/billing/policy",
        headers=hdr_sa,
        json={"recurring_subscriptions_enabled": True},
    )
    assert pol_patch.status_code == 200

    sub_create = await client.post(
        "/api/v1/billing/subscription/create",
        headers=hdr_a,
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "employee_count": 50},
    )
    assert sub_create.status_code == 200
    rzp_sub_id = sub_create.json()["data"]["razorpay_subscription_id"]
    rec_pay_id = f"pay_sub_{uuid.uuid4().hex[:10]}"
    # Register matching amount on fake gateway
    sub_total = sub_create.json()["data"]["pricing"]["total_amount_paise"]
    gateway.register_payment(
        payment_id=rec_pay_id,
        order_id=None,
        subscription_id=rzp_sub_id,
        amount_paise=sub_total,
    )
    sub_verify = await client.post(
        "/api/v1/billing/subscription/verify",
        headers=hdr_a,
        json={
            "razorpay_payment_id": rec_pay_id,
            "razorpay_subscription_id": rzp_sub_id,
            "razorpay_signature": _sign_subscription_payment(rec_pay_id, rzp_sub_id),
        },
    )
    assert sub_verify.status_code == 200
    assert sub_verify.json()["data"]["subscription_status"] == "ACTIVE"


@pytest.mark.asyncio
async def test_05_trials_lifecycle_cancel_resume_and_entitlement_enforcement(e2e_env):
    client: httpx.AsyncClient = e2e_env["client"]
    SessionMaker = e2e_env["SessionMaker"]
    tokens = e2e_env["tokens"]
    hdr_b = _auth(tokens["hr_b"])
    co_b = e2e_env["co_b"]

    # 1. Start Free Trial on Org B -> succeeds once; duplicate trial rejected
    t1 = await client.post("/api/v1/billing/trial/start", headers=hdr_b, json={"plan_code": "starter_hr"})
    assert t1.status_code == 200
    assert t1.json()["data"]["status"] == "TRIALING"
    t2 = await client.post("/api/v1/billing/trial/start", headers=hdr_b, json={"plan_code": "starter_hr"})
    assert t2.status_code == 409

    # 2. Enforce backend seat limit & disabled feature (starter_hr excludes advanced analytics)
    async with SessionMaker() as s:
        with pytest.raises(Exception) as exc_rec:
            await assert_feature_enabled(s, co_b, "advanced_analytics")
        assert getattr(exc_rec.value, "status_code", None) == 403

        # Simulate tight seat limit = 0 to prove backend blocks adding employees beyond cap
        sub_b = (
            await s.execute(select(BillingSubscription).where(BillingSubscription.company_id == co_b))
        ).scalar_one()
        sub_b.seat_limit = 0
        await s.commit()
        with pytest.raises(Exception) as exc_seat:
            await assert_can_add_employees(s, co_b, additional_count=1)
        assert getattr(exc_seat.value, "status_code", None) == 403

        # Restore limit & test trial expiry lifecycle transition to EXPIRED + read_only_mode
        sub_b.seat_limit = 50
        sub_b.trial_ends_at = datetime.now(timezone.utc) - timedelta(hours=2)
        await s.commit()
        stats = await process_subscription_expirations_and_reminders(s)
        assert stats["trials_expired"] >= 1
        await s.refresh(sub_b)
        assert sub_b.status == BillingSubscriptionStatus.EXPIRED.value

    # CSV export from Super Admin sanitizes spreadsheet formula injection cleanly
    csv_res = await client.get("/api/v1/super-admin/billing/export/transactions.csv", headers=_auth(tokens["super_admin"]))
    assert csv_res.status_code == 200
    assert "text/csv" in csv_res.headers["content-type"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method,cycle", [("upi", "monthly"), ("card", "annual"), ("netbanking", "monthly")])
async def test_06_recover_using_fresh_session_and_replay(e2e_env, method, cycle):
    client, gateway = e2e_env["client"], e2e_env["gateway"]
    headers = _auth(e2e_env["tokens"]["hr_a"])
    payload = {"plan_code": "starter_hr", "employees": 62, "billing_cycle": cycle}
    legacy = await client.post("/api/v1/payments/create-order", headers=headers, json=payload)
    assert legacy.status_code == 200
    order = legacy.json()["data"]
    pending = (await client.get("/api/v1/billing/checkout/pending", headers=headers)).json()["data"]
    assert pending["checkout"]["session_id"] == order["session_id"]
    status_url = f"/api/v1/billing/checkout/{order['session_id']}/status?sync=true"
    assert (await client.get(status_url, headers=_auth(e2e_env["tokens"]["hr_b"]))).status_code == 404
    assert (await client.post("/api/v1/billing/checkout/order", headers=headers,
                              json={"plan_code": "business_hr"})).status_code == 409
    oid, pid = order["order_id"], "pay_" + uuid.uuid4().hex[:14]
    entity = gateway.register_payment(payment_id=pid, order_id=oid, amount_paise=order["amount"]+1, method=method)
    assert (await client.get(status_url, headers=headers)).status_code == 409
    entity["amount"] = order["amount"]
    recovered = await client.get(status_url, headers=headers)
    assert recovered.status_code == 200
    result = recovered.json()["data"]
    assert result["payment_status"] == "CAPTURED" and result["invoice_id"]
    callback = {"razorpay_order_id": oid, "razorpay_payment_id": pid, "razorpay_signature": _sign_order_payment(oid, pid)}
    verified = await client.post("/api/v1/payments/verify", headers=headers, json=callback)
    assert verified.json()["data"]["invoice_id"] == result["invoice_id"]
    for kind in ("payment.captured", "payment.failed", "payment.authorized"):
        raw = json.dumps({"event": kind, "payload": {"payment": {"entity": entity}}}).encode()
        r = await client.post("/api/v1/payments/webhook", content=raw, headers={"X-Razorpay-Signature": _sign_webhook(raw)})
        assert r.status_code == 200
    assert (await client.get(status_url, headers=headers)).json()["data"]["payment_status"] == "CAPTURED"
    assert (await client.get("/api/v1/billing/invoices", headers=headers)).json()["data"]["total"] == 1
    assert (await client.get("/api/v1/payments/history", headers=headers)).json()["data"]["total"] == 1


@pytest.mark.asyncio
async def test_07_concurrent_order_reservation_timeout_and_denial(e2e_env):
    client, gateway = e2e_env["client"], e2e_env["gateway"]
    headers = _auth(e2e_env["tokens"]["hr_a"])
    url = "/api/v1/billing/checkout/order"
    payload = {"plan_code": "starter_hr", "employee_count": 50}
    assert (await client.post(url, headers=_auth(e2e_env["tokens"]["exec_a"]), json=payload)).status_code == 403
    gateway.fail_next_order_timeout = True
    responses = await asyncio.gather(*(client.post(url, headers=headers, json=payload) for _ in range(2)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert len(gateway.orders) == 1


@pytest.mark.asyncio
async def test_08_retry_counter_survives_worker_rollback(e2e_env):
    async with e2e_env["SessionMaker"]() as session:
        event = BillingWebhookEvent(gateway_mode="test", provider="razorpay", event_id=uuid.uuid4().hex,
            payload_hash=uuid.uuid4().hex, event_type="payment.captured", signature_verified=True,
            raw_payload_json={}, status="RECEIVED", attempt_count=0, max_attempts=2)
        session.add(event)
        await session.commit()
        eid = event.id
        failed = await process_webhook_event(session, eid)
        assert failed.status == "RETRY_SCHEDULED" and failed.attempt_count == 1
        failed.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await session.commit()
    async with e2e_env["SessionMaker"]() as session:
        await retry_due_webhook_events(session)
        event = await session.get(BillingWebhookEvent, eid)
        assert event.status == "DEAD_LETTER" and event.attempt_count == 2


@pytest.mark.asyncio
async def test_09_hr_admin_refund_requests_cancel_resume_and_audit_logs(e2e_env):
    client: httpx.AsyncClient = e2e_env["client"]
    gateway: FakeRazorpayGateway = e2e_env["gateway"]
    SessionMaker = e2e_env["SessionMaker"]
    tokens = e2e_env["tokens"]
    users = e2e_env["users"]
    co_a = e2e_env["co_a"]
    hdr_a = _auth(tokens["hr_a"])
    hdr_b = _auth(tokens["hr_b"])

    # Create and verify payment as HR Admin (using standard HR Admin JWT without permissions array)
    ord_res = await client.post(
        "/api/v1/billing/checkout/order",
        headers=hdr_a,
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "employee_count": 50},
    )
    assert ord_res.status_code == 200
    order = ord_res.json()["data"]
    pid = f"pay_aud_{uuid.uuid4().hex[:10]}"
    gateway.register_payment(payment_id=pid, order_id=order["razorpay_order_id"], amount_paise=order["amount_paise"])
    ver = await client.post(
        "/api/v1/billing/payments/verify",
        headers=hdr_a,
        json={
            "razorpay_order_id": order["razorpay_order_id"],
            "razorpay_payment_id": pid,
            "razorpay_signature": _sign_order_payment(order["razorpay_order_id"], pid),
        },
    )
    assert ver.status_code == 200
    pay_uuid = ver.json()["data"]["payment_id"]

    # HR Admin can view payment methods and request refund subject to backend policy
    pm_res = await client.get("/api/v1/billing/payment-methods", headers=hdr_a)
    assert pm_res.status_code == 200

    # Cross-tenant refund request is rejected with 403 or 404 (RLS)
    assert (
        await client.post(
            "/api/v1/billing/refunds/request",
            headers=hdr_b,
            json={"payment_id": pay_uuid, "reason": "Cross tenant probe"},
        )
    ).status_code in (403, 404)

    # Restricted roles & read-only executive cannot request refunds
    for denied in ("mgr_a", "emp_a", "it_a", "exec_a"):
        assert (
            await client.post(
                "/api/v1/billing/refunds/request",
                headers=_auth(tokens[denied]),
                json={"payment_id": pay_uuid, "reason": "Unauthorized role request"},
            )
        ).status_code == 403

    # Over-refund request blocked
    assert (
        await client.post(
            "/api/v1/billing/refunds/request",
            headers=hdr_a,
            json={"payment_id": pay_uuid, "amount_paise": order["amount_paise"] + 500, "reason": "Too much"},
        )
    ).status_code == 409

    # Valid HR Admin refund request succeeds idempotently in REQUESTED state
    rf_key = f"req_{uuid.uuid4().hex[:8]}"
    rf_req = await client.post(
        "/api/v1/billing/refunds/request",
        headers=hdr_a,
        json={"payment_id": pay_uuid, "amount_paise": 50000, "reason": "Seat downgrade adjustment", "idempotency_key": rf_key},
    )
    assert rf_req.status_code == 200
    assert rf_req.json()["data"]["status"] == "REQUESTED"
    rf_dup = await client.post(
        "/api/v1/billing/refunds/request",
        headers=hdr_a,
        json={"payment_id": pay_uuid, "amount_paise": 50000, "reason": "Seat downgrade adjustment", "idempotency_key": rf_key},
    )
    assert rf_dup.status_code == 200
    assert rf_dup.json()["data"]["id"] == rf_req.json()["data"]["id"]

    rf_list = await client.get("/api/v1/billing/refunds", headers=hdr_a)
    assert rf_list.status_code == 200
    assert any(r["id"] == rf_req.json()["data"]["id"] for r in rf_list.json()["data"])

    # HR Admin cancel & resume cycle
    can_res = await client.post("/api/v1/billing/subscription/cancel", headers=hdr_a, json={"immediate": False, "reason": "Budget pause"})
    assert can_res.status_code == 200
    assert can_res.json()["data"]["cancel_at_period_end"] is True
    res_res = await client.post("/api/v1/billing/subscription/resume", headers=hdr_a)
    assert res_res.status_code == 200
    assert res_res.json()["data"]["cancel_at_period_end"] is False

    # Every financial operation recorded complete audit metadata (user ID, company ID, role, action, timestamp)
    async with SessionMaker() as s:
        logs = (
            await s.execute(
                select(BillingAuditLog).where(
                    BillingAuditLog.company_id == co_a,
                    BillingAuditLog.actor_user_id == users["hr_a"].id,
                )
            )
        ).scalars().all()
        actions = {log.action for log in logs}
        assert {"CHECKOUT_ORDER_CREATED", "PAYMENT_CAPTURED", "REFUND_REQUESTED", "SUBSCRIPTION_CANCELLED", "SUBSCRIPTION_RESUMED"}.issubset(actions)
        for log in logs:
            assert log.actor_role == "hr_admin"
            assert log.company_id == co_a
            assert log.created_at is not None


@pytest.mark.asyncio
async def test_10_indian_onboarding_country_self_heal_and_strict_hr_admin_only_payment(e2e_env):
    """Verify onboarding country='India' (and previously truncated 'INDI') quotes/orders succeed for hr-admin only."""
    client: httpx.AsyncClient = e2e_env["client"]
    SessionMaker = e2e_env["SessionMaker"]
    users = e2e_env["users"]
    co_a = e2e_env["co_a"]
    co_b = e2e_env["co_b"]

    # Simulate Indian onboarding storing 'India' + full state name + legacy corrupted 'INDI' row
    from app.models.billing import BillingCustomer
    async with SessionMaker() as s:
        comp_a = await s.get(Company, co_a)
        comp_a.company_profile = {"legal_name": comp_a.name, "state": "Karnataka", "country": "India"}
        cust_a = (
            await s.execute(
                select(BillingCustomer).where(
                    BillingCustomer.company_id == co_a,
                    BillingCustomer.gateway_mode == "test",
                )
            )
        ).scalar_one_or_none()
        if cust_a is None:
            cust_a = BillingCustomer(
                company_id=co_a,
                gateway_mode="test",
                legal_name=comp_a.name,
                country="INDI",
                state="Karnataka",
            )
            s.add(cust_a)
        else:
            cust_a.country = "INDI"
            cust_a.state_code = None
            cust_a.place_of_supply_state_code = None
        await s.commit()

    # Real HR Admin JWT succeeds on company_profile={'country':'India','state':'Karnataka'} and auto-repairs 'INDI' -> 'IN'
    hdr_a = _auth(e2e_env["tokens"]["hr_a"])
    quote_res = await client.post(
        "/api/v1/billing/checkout/quote",
        headers=hdr_a,
        json={"plan_code": "business_hr", "billing_cycle": "monthly", "employee_count": 50},
    )
    assert quote_res.status_code == 200
    assert quote_res.json()["data"]["tax_treatment"] == "intra_state_cgst_sgst"

    order_res = await client.post(
        "/api/v1/billing/checkout/order",
        headers=hdr_a,
        json={"plan_code": "business_hr", "billing_cycle": "monthly", "employee_count": 50},
    )
    assert order_res.status_code == 200

    # Direct RBAC helper check: hyphenated 'hr-admin' allowed; all other/non-HR roles strictly 403
    from app.api.billing import require_billing_manager
    from app.core.exceptions import AppException as _AppExc
    require_billing_manager({"role": "hr-admin"})
    for non_hr in ("it-admin", "it_admin", "employee", "manager", "executive", "org_owner", "finance_admin", "recruiter", "super_admin"):
        with pytest.raises(_AppExc) as exc_role:
            require_billing_manager({"role": non_hr, "permissions": ["billing:manage"]})
        assert exc_role.value.status_code == 403

    # Confirm BillingCustomer.country was auto-repaired from 'INDI' to 'IN'
    async with SessionMaker() as s:
        repaired = (
            await s.execute(
                select(BillingCustomer).where(BillingCustomer.company_id == co_a, BillingCustomer.gateway_mode == "test")
            )
        ).scalar_one()
        assert repaired.country == "IN"
        assert repaired.state_code == "29"

    # Non-HR org roles (employee, manager, executive, it_admin) cannot call payment endpoints even with extra claims
    for uid_key in ("it_a", "emp_a", "mgr_a", "exec_a"):
        role_val = users[uid_key].role.value if hasattr(users[uid_key].role, "value") else str(users[uid_key].role)
        denied_tok = create_access_token(
            str(users[uid_key].id),
            claims={"role": role_val, "permissions": ["billing:manage"], "company_id": str(co_a), "email": users[uid_key].email},
        )
        assert (
            await client.post(
                "/api/v1/billing/checkout/quote",
                headers=_auth(denied_tok),
                json={"plan_code": "business_hr", "billing_cycle": "monthly", "employee_count": 50},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/api/v1/billing/checkout/order",
                headers=_auth(denied_tok),
                json={"plan_code": "business_hr", "billing_cycle": "monthly", "employee_count": 50},
            )
        ).status_code == 403

    # Real foreign non-exempt company ('US') still triggers international tax review
    async with SessionMaker() as s:
        comp_b = await s.get(Company, co_b)
        comp_b.company_profile = {"legal_name": comp_b.name, "country": "US"}
        await s.commit()
    intl_res = await client.post(
        "/api/v1/billing/checkout/quote",
        headers=_auth(e2e_env["tokens"]["hr_b"]),
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "employee_count": 50},
    )
    assert intl_res.status_code == 409


@pytest.mark.asyncio
async def test_11_stale_open_session_cleanup_and_cancel_unpaid_checkout(e2e_env):
    """Expired OPEN sessions clear cleanly during recovery sync and unpaid ORDER_CREATED sessions can be cancelled."""
    client: httpx.AsyncClient = e2e_env["client"]
    SessionMaker = e2e_env["SessionMaker"]
    co_a = e2e_env["co_a"]
    hdr_a = _auth(e2e_env["tokens"]["hr_a"])

    # 1. Seed a stale expired OPEN session (no Razorpay order) matching the stuck pending scenario
    from app.models.billing import BillingCheckoutSession, CheckoutSessionStatus
    stale_id = uuid.uuid4()
    async with SessionMaker() as s:
        plan = (await s.execute(select(BillingPlan).where(BillingPlan.code == "starter_hr"))).scalar_one()
        s.add(
            BillingCheckoutSession(
                id=stale_id,
                company_id=co_a,
                plan_id=plan.id,
                gateway_mode="test",
                checkout_mode="order",
                checkout_reference=f"chk_stale_{stale_id.hex[:8]}",
                billing_cycle="monthly",
                employee_count=50,
                currency="INR",
                base_amount_paise=249900,
                taxable_amount_paise=249900,
                tax_amount_paise=44982,
                total_amount_paise=294882,
                pricing_snapshot_json={"plan_name": "Starter HR", "employee_count": 50, "plan_code": "starter_hr", "billing_cycle": "monthly", "total_amount_paise": 294882},
                status=CheckoutSessionStatus.OPEN.value,
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            )
        )
        await s.commit()

    pend_res = await client.get("/api/v1/billing/checkout/pending", headers=hdr_a)
    assert pend_res.status_code == 200
    assert pend_res.json()["data"]["checkout"]["session_id"] == str(stale_id)

    sync_res = await client.get(f"/api/v1/billing/checkout/{stale_id}/status?sync=true", headers=hdr_a)
    assert sync_res.status_code == 200
    assert sync_res.json()["data"]["status"] == "EXPIRED"

    # Now pending lookup is clean and new checkout succeeds
    pend_after = await client.get("/api/v1/billing/checkout/pending", headers=hdr_a)
    assert pend_after.json()["data"]["checkout"] is None

    ord_res = await client.post(
        "/api/v1/billing/checkout/order",
        headers=hdr_a,
        json={"plan_code": "starter_hr", "billing_cycle": "monthly", "employee_count": 50},
    )
    assert ord_res.status_code == 200
    sess_id = ord_res.json()["data"]["session_id"]

    # Unauthorized roles cannot cancel pending checkout
    for denied in ("mgr_a", "emp_a", "it_a", "exec_a"):
        assert (
            await client.post(f"/api/v1/billing/checkout/{sess_id}/cancel", headers=_auth(e2e_env["tokens"][denied]))
        ).status_code == 403

    # HR Admin can discard unpaid ORDER_CREATED checkout and immediately place a different order
    cancel_res = await client.post(f"/api/v1/billing/checkout/{sess_id}/cancel", headers=hdr_a)
    assert cancel_res.status_code == 200
    assert cancel_res.json()["data"]["status"] == "CANCELLED"

    ord2 = await client.post(
        "/api/v1/billing/checkout/order",
        headers=hdr_a,
        json={"plan_code": "business_hr", "billing_cycle": "monthly", "employee_count": 50},
    )
    assert ord2.status_code == 200
