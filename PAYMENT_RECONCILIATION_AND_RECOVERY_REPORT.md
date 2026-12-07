# Payment Reconciliation, Recovery & Gateway Integration Report

## Status: Tasks 20–21 PASS (PostgreSQL Verified Post-Edit) | Task 22 BLOCKED (No Payout PSP Client)

Verified in [payment_batch_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/payroll/payment_batch_service.py), [razorpay_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/razorpay_service.py), [marketplace_service.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/services/marketplace_service.py), [test_payment_reconciliation_recovery.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payment_reconciliation_recovery.py), [test_payroll_payment_batches_e2e.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_payroll_payment_batches_e2e.py), and [test_batch5_p1_modules.py](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_batch5_p1_modules.py).

## 1. Payment Batch Lifecycle & Bank File Formats (Task 20)

- End-to-end maker-checker payment batch workflow (`DRAFT` -> `VALIDATED` -> `PENDING_APPROVAL` -> `APPROVED` -> `SUBMITTED` -> partial/full reconciliation) verified via API in `test_payroll_payment_batches_e2e.py` (Super Admin strictly blocked `403`, cross-tenant isolated `404`).
- Verified bank file export formats in `test_bank_formats_and_utr_reconciliation_with_single_repayout`: `ICICI_CORPORATE`, `HDFC_ENET_CSV`, `SBI_CMP_TXT` (`|`-delimited `.txt`), and `GENERIC_NEFT_RTGS_CSV`.
- Draft unapproved batches cannot generate bank files (`409 Conflict`).

## 2. Reconciliation Guards & Idempotent Failure Recovery (Task 21)

Verified against disposable PostgreSQL 18 (`127.0.0.1:55441/payroll_verify_f0d28ca51a70`) in `tests/test_payment_reconciliation_recovery.py`:
- **Cross-Tenant Feed Rejection**: Foreign `company_id` attempting `reconcile_bank_feed` rejected with `HTTP 404`.
- **Duplicate UTR Prevention**: Duplicate case-insensitive UTR in the same bank feed rejected atomically with `HTTP 400 INVALID_BANK_FEED` (`"duplicate UTR"`).
- **Amount Mismatch Protection**: Mismatched paise amount in feed rejected atomically with `HTTP 400 INVALID_BANK_FEED` (`"amount mismatch"`) without partial commits.
- **Immutable Paid-Item Protection**: Attempting to flip a `PAID` item back to `FAILED` rejected with `HTTP 400 INVALID_BANK_FEED` (`"paid payout cannot be changed by a later feed."`).
- **Partial Settlement & Idempotent Re-Payout Recovery**:
  - Partial feed (`e1 PAID` with unique UTR, `e2 FAILED` with `INVALID_IFSC`) updates payslips accurately and spawns exactly one linked `RP` replacement draft batch (`repayout_batch_id`).
  - Replaying identical bank feed returns the same `repayout_batch_id`.
  - Calling `PaymentBatchService.retry_failed_items` afterwards returns the exact same idempotent replacement batch (`PaymentBatchItem` count remains `1`; parent `PayrollPaymentTransaction` count remains `2`).

## 3. Payment Gateway / Bank PSP Sandbox Integration (Task 22 — BLOCKED)

- Inspected `app/services/razorpay_service.py` (handles SaaS subscription billing only) and `app/services/marketplace_service.py` (`RAZORPAYX` integration is a pull bank-transaction validation stub returning `external_acknowledgement: False` with no outbound disbursement HTTP client or sandbox payout credentials).
- Live payout PSP API initiation/webhook settlement cannot be executed or verified from this repository (`BLOCKED`). Bank file exports + manual/uploaded UTR bank-feed reconciliation remain the supported production settlement path.

## 4. Reproducible Post-Edit Verification Evidence

- **PostgreSQL Batch 2 (`47 passed in 179.82s`)**: includes `test_payroll_payment_batches_e2e.py` and `test_payment_reconciliation_recovery.py`.
- `tests/test_batch5_p1_modules.py -k "bank_formats"`: **`1 passed, 8 deselected in 15.56s`**.
