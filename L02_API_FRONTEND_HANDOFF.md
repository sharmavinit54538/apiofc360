# L02 API and frontend handoff

`POST /leaves/apply` accepts optional `Idempotency-Key` (1–128 nonblank characters). Keep one key for retries of the same user action; generate a new key for a new application. A matching retry returns the current representation of the original request. Reuse with changed payload returns HTTP 409 `IDEMPOTENCY_KEY_CONFLICT`. Overlap returns HTTP 409 `LEAVE_DATE_OVERLAP`; insufficient balance returns HTTP 400 `INSUFFICIENT_LEAVE_BALANCE`; missing allocation returns HTTP 400 `LEAVE_POLICY_NOT_CONFIGURED`.

The frontend should disable repeat submission while pending, retain the key through network retries, show structured errors, and refresh leave history and balance after success. Review and cancel do not yet support idempotency keys. The current response envelope remains `APIResponse`.
