# OFC360 Payroll Bank-File Disbursement & PSP Retirement Report (Task 02)

- **Repository**: `C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360` (branch `dev`)
- **Product Scope Decision**: **Bank-File-Based Salary Disbursement Only (`BANK_FILE`)**
- **Bank-File Disbursement Mode**: **`COMPLETE`** (verified on live PostgreSQL 18 via `tests/test_payroll_payment_batches_e2e.py`, `tests/test_payment_reconciliation_recovery.py`, `tests/test_payout_provider_and_webhooks.py`, and `tests/test_batch5_p1_modules.py -k bank_formats`)
- **Automated Direct PSP Salary Payout (RazorpayX)**: **`NOT APPLICABLE`** (intentionally removed from payroll product scope; no `RAZORPAYX_*` credentials or payout webhooks required)
- **SaaS Subscription Billing (`app/api/payments.py` & `app/services/razorpay_service.py`)**: **`PRESERVED & VERIFIED`** (`tests/test_payments_razorpay.py`, `tests/test_security_fixes.py -k Razorpay`)

## 1. Active Bank-File Disbursement Capability ([`app/services/payroll/payout_provider_adapter.py`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/payout_provider_adapter.py))

- **`BankFilePayoutAdapter` (`BANK_FILE`, Sole Supported Mode)**:
  - Enabled by default (`enabled=True`, `requires_external_credentials=False`, `missing_requirements=()`).
  - Supports **ICICI Corporate CSV (`ICICI_CORPORATE_CSV` / `ICICI_CORPORATE`)**, **HDFC ENet CSV (`HDFC_ENET_CSV`)**, **SBI CMP TXT (`SBI_CMP_TXT`)**, and **Generic NEFT/RTGS/IMPS CSV (`GENERIC_NEFT_RTGS_CSV`)** corporate bank upload files, paired with authorized manual bank-statement / UTR reconciliation.
  - Removed `RazorpayXPayoutAdapter`, `RAZORPAYX_*` environment credential dependencies, `PAYROLL_PSP_PAYOUTS_ENABLED`, and live third-party PSP REST calls completely from payroll services.
  - Calling `get_payout_adapter("RAZORPAYX")` fails closed with **`HTTP 410 DIRECT_PSP_PAYOUT_RETIRED`**.

## 2. Retired Direct PSP & Webhook Endpoints ([`app/api/v2/payroll/payment_batches.py`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/payroll/payment_batches.py))

| Endpoint / Route | Behavior After Removal | OpenAPI Schema |
| :--- | :--- | :--- |
| `GET /api/v2/payroll/payment-batches/capabilities` | Advertises **`BANK_FILE` only** (`enabled: true`, `requires_external_credentials: false`) | Active (`200 OK`) |
| `POST /api/v2/payroll/payment-batches/{batchId}/dispatch-psp` | Safely retired behind RBAC + tenant check -> **`HTTP 410 DIRECT_PSP_PAYOUT_RETIRED`** | Excluded (`include_in_schema=False`, `deprecated=True`) |
| `POST /api/v2/payroll/payment-batches/{batchId}/sync-psp-status` | Safely retired behind RBAC + tenant check -> **`HTTP 410 DIRECT_PSP_PAYOUT_RETIRED`** | Excluded (`include_in_schema=False`, `deprecated=True`) |
| `POST /api/v2/payroll/payment-batches/webhooks/{provider}` | `webhook_router` unmounted from `app/api/v2/payroll/router.py` -> **`HTTP 404 Not Found`** (zero unauthenticated webhook surface) | Removed |

## 3. Preserved Financial Safety, History & Core Workflows ([`app/services/payroll/payment_batch_service.py`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/payment_batch_service.py))

1. **Historical Record & Migration Integrity**:
   - Applied Alembic migrations (`20261207100002`) remain completely untouched.
   - Read-only ORM mapping for [`PayoutWebhookEvent`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/models/payroll_models.py#L1387) (`payout_webhook_events`) and historical columns (`provider_code`, `provider_payout_id`) remain intact so historical audit logs, settlement items, and payment transactions never break schema parity or lose data.
   - Any legacy `PaymentBatchItem(status="UNKNOWN")` rows remain strictly protected from blind retries (`HTTP 409 PAYOUT_STATUS_UNKNOWN_RECONCILE_FIRST`) until verified via bank-statement / UTR reconciliation.
2. **Duplicate Payment & Maker-Checker Protections**:
   - `PaymentBatchService` preserves dual-control approval (`maker != checker`), `Idempotency-Key` enforcement on bank submission, duplicate UTR rejection (`400 INVALID_BANK_FEED`), amount-mismatch rejection, never-`PAID`-without-verified-evidence rules, single-repayout batch recovery, FnF settlement payments, and Gratuity authorization gates.
