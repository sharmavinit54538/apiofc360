# OFC360 Payroll Global OpenAPI Verification Report (Task 03)

- **Repository**: `C:\Users\Dell\OneDrive\Desktop\ofcb\apiofc360` (branch `dev`)
- **Status**: **`COMPLETE`** (verified post-PSP-removal via [`tests/test_openapi_generation.py`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/tests/test_openapi_generation.py))

## 1. Root Cause & Route Maintenance Verified

- Resolved missing runtime `AsyncSession` import in [`app/api/v2/wellness_api.py`](file:///C:/Users/Dell/OneDrive/Desktop/ofcb/apiofc360/app/api/v2/wellness_api.py#L21) so global `create_app().openapi()` serializes cleanly.
- Verified that retired direct PSP endpoints (`/payment-batches/{batchId}/dispatch-psp`, `/payment-batches/{batchId}/sync-psp-status`) and unmounted webhook route (`/payment-batches/webhooks/{provider}`) are **excluded** from published OpenAPI schemas, while all active bank-file routes (`/payment-batches/capabilities`, `/bank-file`, `/reconcile`) remain present.

## 2. Verified Live Schema & Route Telemetry

| Metric | Observed Result |
| :--- | :---: |
| **Total Global OpenAPI Paths** | **`2,014`** |
| **Total Global Component Schemas** | **`1,603`** |
| **Serialized OpenAPI JSON Size** | **`3,166,971` bytes** (`~3.02 MiB`) |
| **Mounted `/api/v2/payroll` OpenAPI Paths** | **`211`** |
| **Mounted `/api/v1/payroll` OpenAPI Paths** | **`213`** |
| **Retired Direct PSP & Webhook OpenAPI Paths** | **`0`** (strictly asserted absent) |
| **Unresolved `ForwardRef(` Occurrences** | **`0`** |
| **Duplicate Operation IDs in `/api/v2/payroll`** | **`0`** |
| **HTTP `GET /openapi.json` (`ENABLE_DOCS=True`)** | `200 OK` |
| **HTTP `GET /docs` (`ENABLE_DOCS=True`)** | `200 OK` (contains `SwaggerUIBundle`) |
| **Default Production Docs Flag (`ENABLE_DOCS=False`)** | Disabled intentionally unless explicitly enabled via settings |

## 3. Non-Payroll Pre-Existing Duplicate Operation ID Warnings

FastAPI emits duplicate `operationId` warnings exclusively on pre-existing non-payroll endpoints outside payroll scope:
- `app/api/v1/ai_workforce.py`
- `app/api/settings.py`
- `app/api/v2/reports_api.py`
- `app/main.py` (`liveness`, `health_ready`, `root` GET+HEAD aliases)

Zero duplicate `operationId`s occur under `/api/v2/payroll/*`.
