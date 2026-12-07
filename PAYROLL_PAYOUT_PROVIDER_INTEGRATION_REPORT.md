# OFC360 Payroll Payout Provider Integration & Webhook Report (Task 02)

- **Repository**: `C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360` (branch `dev`)
- **Architecture & Bank-File Mode**: **`COMPLETE`** (verified on real PostgreSQL 18 via `tests/test_payout_provider_and_webhooks.py`, `tests/test_payment_reconciliation_recovery.py`, and `tests/test_payroll_payment_batches_e2e.py`)
- **Automated Live PSP Sandbox Disbursement**: **`BLOCKED`** — No live RazorpayX / bank PSP sandbox credentials (`RAZORPAYX_KEY_ID`, `RAZORPAYX_KEY_SECRET`, `RAZORPAYX_ACCOUNT_NUMBER`, `RAZORPAYX_WEBHOOK_SECRET`) are configured (`PAYROLL_PSP_PAYOUTS_ENABLED` defaults to `false`). OFC360 subscription billing keys (`RAZORPAY_KEY_ID` etc.) are strictly isolated and never used as salary payout authority.

## 1. Provider-Independent Adapter Architecture ([`app/services/payroll/payout_provider_adapter.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/payout_provider_adapter.py))

- **`PayoutProviderAdapter` Abstract Interface**: `capability()`, `initiate_payout(...)`, `fetch_payout_status(...)`, `verify_webhook_signature(...)`, `parse_webhook_event(...)`.
- **`BankFilePayoutAdapter` (`BANK_FILE`, Default Enabled)**: Verified bank payment advice export (`ICICI`, `HDFC`, `SBI`, `NEFT`/`RTGS`/`IMPS`) paired with manual UTR reverse-feed upload & finance reconciliation.
- **`RazorpayXPayoutAdapter` (`RAZORPAYX`, Gated Off by Default)**:
  - Integrates official REST v1 flow: `POST /v1/contacts` -> `POST /v1/fund_accounts` -> `POST /v1/payouts` with `X-Payout-Idempotency` header (`<= 36` chars) and `GET /v1/payouts/{id}` status lookup.
  - Fails closed with `HTTP 503 PAYOUT_PROVIDER_NOT_CONFIGURED` reporting exact `missing_requirements` when `PAYROLL_PSP_PAYOUTS_ENABLED` is `false` or credentials are absent.
  - Constant-time HMAC-SHA256 verification (`hmac.compare_digest`) for `X-Razorpay-Signature`.
  - Redacts secrets/Auth headers via `sanitize_provider_message()` and masks bank account numbers via `mask_account_number()` (trailing 4 digits only).

## 2. Financial Safety Controls & Canonical State Machine ([`app/services/payroll/payment_batch_service.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/payment_batch_service.py))

1. **`UNKNOWN` Ambiguous-Outcome Guard (Anti-Double-Disbursement)**:
   - Any PSP network timeout (`httpx.TimeoutException`), transport error, or HTTP `>= 500` records `PaymentBatchItem.status = "UNKNOWN"` (NOT `FAILED`).
   - `recompute_batch_totals()` counts `UNKNOWN` inside pending unresolved items so `reconcile_batch()` blocks batch closure until resolved.
   - `retry_item()` and `retry_failed_items()` fail closed with **`HTTP 409 PAYOUT_STATUS_UNKNOWN_RECONCILE_FIRST`** on `UNKNOWN` items — preventing accidental second payouts without provider status lookup (`POST /payment-batches/{batchId}/sync-psp-status`) or webhook resolution.
2. **Webhook Replay Protection & Cross-Tenant Isolation**:
   - Persists deduplicated webhook deliveries in [`payout_webhook_events`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/payroll_models.py) (`uq_payout_webhook_provider_event` on `(provider, event_id)`, created in migration `20261207100002`).
   - Replayed webhooks with matching `(provider, event_id)` return deduplicated idempotently without double-posting `PayrollPaymentTransaction` or corrupting item states.
   - Rejects invalid signatures (`401`/`403`) cleanly without leaking webhook secret material.
   - Supports canonical `REVERSED` outcome transitions for post-credit bank reversals.

## 3. Verified Payroll V2 Endpoints ([`app/api/v2/payroll/payment_batches.py`](file:///c:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/payment_batches.py))

- `GET /api/v2/payroll/payment-batches/capabilities` — Explicit runtime mode/credential readiness advertisement (`BANK_FILE` enabled vs `RAZORPAYX` disabled until credentials provisioned).
- `POST /api/v2/payroll/payment-batches/{batchId}/dispatch-psp` — Initiates PSP payouts (requires `PAYROLL_PAYMENT_INITIATE`, approved batch, enabled PSP adapter).
- `POST /api/v2/payroll/payment-batches/{batchId}/sync-psp-status` — Polls provider API to resolve `PROCESSING` / `UNKNOWN` items.
- `POST /api/v2/payroll/payment-batches/webhooks/{provider}` (mounted on dedicated `webhook_router` without user JWT, authenticated strictly via constant-time provider HMAC signature).
