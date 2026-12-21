# OFC360 Payroll v2 — Frontend Integration Handover

> All endpoints, field names, monetary units, and permissions in this document are verified directly from the backend routers under `app/api/v2/payroll/`.
> Monetary fields ending in `_paise` are integer paise (`100 paise = ₹1.00`).

---

## 1. Response Envelope

All JSON endpoints return:

```json
{
  "success": true,
  "data": { ... },
  "message": "Operation successful"
}
```

File download endpoints (`csv`, `xlsx`, `tally_xml`, `tally_csv`) return raw bytes with `Content-Disposition: attachment; filename="..."` and the appropriate `media_type`.

---

## 2. Cheque & Cash Payments (`app/api/v2/payroll/cheque_cash_payments.py`)

Base prefix: `/api/v2/payroll`

### Cheque Endpoints

| Method | Path | Summary |
| --- | --- | --- |
| `POST` | `/cheque-payments` | Create draft cheque salary payment (`201`) |
| `GET` | `/cheque-payments` | List cheque salary payments |
| `POST` | `/cheque-payments/{paymentId}/submit-approval` | Submit cheque payment for approval |
| `POST` | `/cheque-payments/{paymentId}/approve` | Approve cheque payment (maker-checker) |
| `POST` | `/cheque-payments/{paymentId}/issue` | Mark cheque as issued |
| `POST` | `/cheque-payments/{paymentId}/clear` | Mark issued cheque as cleared and settle payable balance |
| `POST` | `/cheque-payments/{paymentId}/bounce` | Record bounced cheque |
| `POST` | `/cheque-payments/{paymentId}/cancel` | Cancel non-cleared cheque payment |

**Create Request (`ChequePaymentCreateRequest`):**

```json
{
  "employee_id": "uuid",
  "payroll_run_id": "uuid",
  "company_bank_account_id": "uuid",
  "amount_paise": 5000000,
  "cheque_number": "CHQ-000123",
  "cheque_date": "2026-12-21",
  "remarks": "Optional remarks"
}
```

**Issue Request (`ChequeIssueRequest`):** `{ "issue_date": "YYYY-MM-DD?", "payment_reference": "string?" }`  
**Clear Request (`ChequeClearRequest`):** `{ "clearance_date": "YYYY-MM-DD?", "payment_reference": "string?" }`  
**Bounce Request (`ChequeBounceRequest`):** `{ "bounce_reason": "string (min 3 chars)" }`

**Cheque Response Object (`_cheque_dict`):**

```json
{
  "id": "uuid",
  "company_id": "uuid",
  "employee_id": "uuid",
  "payroll_run_id": "uuid",
  "payslip_id": "uuid|null",
  "company_bank_account_id": "uuid",
  "amount_paise": 5000000,
  "cheque_number": "CHQ-000123",
  "cheque_date": "2026-12-21",
  "issue_date": "YYYY-MM-DD|null",
  "clearance_date": "YYYY-MM-DD|null",
  "payment_reference": "string|null",
  "bounce_reason": "string|null",
  "remarks": "string|null",
  "status": "string",
  "created_at": "ISO-8601|null"
}
```

### Cash Endpoints

| Method | Path | Summary |
| --- | --- | --- |
| `POST` | `/cash-payments` | Create draft cash salary voucher (`201`) |
| `GET` | `/cash-payments` | List cash salary payments |
| `POST` | `/cash-payments/{paymentId}/submit-approval` | Submit cash payment for approval |
| `POST` | `/cash-payments/{paymentId}/approve` | Approve cash payment (maker-checker) |
| `POST` | `/cash-payments/{paymentId}/pay` | Record cash salary disbursement |
| `POST` | `/cash-payments/{paymentId}/acknowledge` | Record employee acknowledgment |
| `POST` | `/cash-payments/{paymentId}/reconcile` | Reconcile cash voucher |
| `POST` | `/cash-payments/{paymentId}/cancel` | Cancel non-paid cash voucher |

**Create Request (`CashPaymentCreateRequest`):**

```json
{
  "employee_id": "uuid",
  "payroll_run_id": "uuid",
  "amount_paise": 1500000,
  "cash_voucher_number": "CV-2026-001",
  "payment_date": "2026-12-21",
  "remarks": "Optional remarks"
}
```

**Pay Request (`CashPayRequest`):** `{ "payment_date": "YYYY-MM-DD?", "received_by": "string?", "receipt_attachment": "string?" }`  
**Acknowledge Request (`CashAcknowledgeRequest`):** `{ "received_by": "string?" }`

**Cash Response Object (`_cash_dict`):**

```json
{
  "id": "uuid",
  "company_id": "uuid",
  "employee_id": "uuid",
  "payroll_run_id": "uuid",
  "payslip_id": "uuid|null",
  "amount_paise": 1500000,
  "cash_voucher_number": "CV-2026-001",
  "payment_date": "YYYY-MM-DD|null",
  "received_by": "string|null",
  "receipt_attachment": "string|null",
  "employee_acknowledgment": true,
  "acknowledged_at": "ISO-8601|null",
  "reconciled_at": "ISO-8601|null",
  "compliance_warnings": [],
  "remarks": "string|null",
  "status": "string",
  "created_at": "ISO-8601|null"
}
```

**Permissions:** `PAYROLL_READ`, `PAYROLL_PAYMENT_INITIATE`, `PAYROLL_APPROVE`, `PAYROLL_PAYMENT_RECONCILE`.

---

## 3. Compensation (`app/api/v2/payroll/compensation.py`)

| Method | Path | Summary |
| --- | --- | --- |
| `GET` | `/compensations` | List compensations (`page`, `limit`, `department`, `search`) |
| `GET` | `/compensations/export` | Download CSV (`compensations_export.csv`) |
| `GET` | `/compensations/{employeeId}` | Get active compensation for employee |
| `PUT` | `/compensations/{employeeId}` | Assign or update employee CTC structure |
| `GET` | `/compensations/{employeeId}/history` | Get compensation history |
| `GET` | `/compensation/reconciliation/preview` | Preview legacy CTC vs employer cost discrepancies |
| `GET` | `/compensation/reconciliation/proposals` | List CTC reconciliation proposals |
| `POST` | `/compensation/reconciliation/proposals` | Create CTC reconciliation proposal (`201`) |
| `POST` | `/compensation/reconciliation/proposals/{proposalId}/approve` | Approve & apply proposal (maker-checker) |
| `POST` | `/compensation/reconciliation/proposals/{proposalId}/reject` | Reject proposal |
| `POST` | `/compensation/bulk-import/preview` | Preview bulk compensation import |
| `POST` | `/compensation/bulk-import/apply` | Apply bulk import from preview token |
| `POST` | `/compensation/revisions/{revisionId}/approve` | Approve compensation revision |
| `POST` | `/compensation/revisions/{revisionId}/reject` | Reject compensation revision |

**Canonical Compensation Detail Fields (`_comp_detail`):**

- `id`, `employee_id`, `company_id`, `effective_date`, `status`, `remarks`, `created_at`
- `ctc_annual_paise`, `ctc_annual_inr`, `ctc_annual_inr_paise`, `ctc_annual_major`
- `basic_monthly_paise`, `basic_monthly_inr`, `basic_monthly_inr_paise`, `basic_monthly_major`
- `hra_monthly_paise`, `hra_monthly_inr`, `hra_monthly_inr_paise`, `hra_monthly_major`
- `special_allowance_monthly_paise`, `special_allowance_monthly_inr`, `special_allowance_monthly_inr_paise`, `special_allowance_monthly_major`
- `currency` (default `"INR"`), `fx_rate_to_inr` (string decimal)

**Permissions:** `PAYROLL_READ`, `PAYROLL_SALARY_MANAGE`, `PAYROLL_APPROVE`.

---

## 4. Payroll Configuration (`app/api/v2/payroll/config.py`)

| Method | Path | Summary |
| --- | --- | --- |
| `GET` | `/config` | Get active tenant payroll configuration (flat + `sections`) |
| `PUT` / `PATCH` | `/config` | Update or partially update configuration |
| `GET` | `/config/history` | Get configuration revision history |
| `GET` | `/config/audit` | Get configuration audit logs |
| `POST` | `/config/reset` | Reset configuration to statutory defaults |

**`sections` keys returned by `GET /config`:**

- `general`: `payroll_frequency`, `payroll_processing_day`, `salary_payment_date`, `payroll_cutoff_date`, `financial_year_start`, `currency`, `working_days_policy`, `rounding_policy`
- `banking`: `bank_name`, `bank_ifsc`, `default_payment_mode`, `bank_branch`, `account_holder_name`, `bank_file_format`, `cash_payment_warning_threshold_paise`
- `attendance_overtime`: `overtime_enabled`, `overtime_weekend_enabled`, `overtime_holiday_enabled`, `overtime_multiplier_weekend`, `overtime_multiplier_holiday`, `overtime_multiplier_night`, `hourly_salary_basis`, `lop_basis`
- `approval`: `payroll_maker_checker_enforced`, `approval_levels`, `allow_reopen_finalized_payroll`, `payment_approval_required`, `auto_lock_payroll`

**Permissions:** `PAYROLL_READ`, `PAYROLL_SETTINGS_MANAGE`.

---

## 5. Company Bank Accounts (`app/api/v2/payroll/company_bank.py`)

| Method | Path | Summary |
| --- | --- | --- |
| `GET` | `/company-bank-accounts` | List tenant company bank accounts (masked) |
| `POST` | `/company-bank-accounts` | Create company bank account (`201`) |
| `PUT` / `PATCH` | `/company-bank-accounts/{accountId}` | Update company bank account |
| `DELETE` | `/company-bank-accounts/{accountId}` | Deactivate company bank account |
| `GET` | `/companies/{companyId}/bank-accounts` | Get bank accounts for company |

**Serialized fields:** `id`, `company_id`, `bank_name`, `bank_branch`, `bank_file_format`, `account_number_masked`, `ifsc_code`, `account_holder_name`, `account_type`, `currency`, `supported_payment_modes`, `is_primary`, `is_active`.

**Permissions:** `PAYROLL_READ`, `PAYROLL_PAYMENT_INITIATE`, `PAYROLL_PAYMENT_RECONCILE`, `PAYROLL_SETTINGS_MANAGE`.

---

## 6. Accounting Journal & Exports (`app/api/v2/payroll/accounting.py`)

| Method | Path | Query / Body |
| --- | --- | --- |
| `GET` | `/accounting-export` | `?periodId=<uuid>&financialYear=2026-2027&format=json\|csv\|xlsx\|tally_xml\|tally_csv` |
| `POST` | `/gl-mappings` | `{ provider, source_key, account_code, account_name, account_type }` |
| `POST` | `/journals/build` | `{ period_id, provider }` |
| `POST` | `/journals/export` | `{ period_id, export_format }` |
| `POST` | `/expenses` | `{ expense_date, category, amount_paise, description, idempotency_key, employee_id?, external_reference? }` |
| `POST` | `/reconciliations` | `{ period_id, provider, external_entries }` |

Invalid `periodId` returns HTTP `422` with `code: "INVALID_PERIOD_UUID"`.

**Permissions:** `PAYROLL_REPORTS`, `PAYROLL_READ`, `PAYROLL_SETTINGS_MANAGE`, `PAYROLL_FINALIZE`, `PAYROLL_PAYMENT_RECONCILE`, `PAYROLL_APPROVE`.
