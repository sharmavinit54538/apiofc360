# Security review

Every `/api/v1/ai/leave*`, `/api/v1/ai-hub/leave-assistant*`, and legacy `/api/v1/leave-assistant*` route uses authenticated server-side tenant context. Detail lookup filters tenant and allowed employee IDs in SQL and returns the same 404 for inaccessible and absent IDs. Team-scoped managers see request dates and status, while leave and rejection reasons are redacted. HR Admin and Company Admin remain tenant-scoped; Super Admin is forbidden. The LLM never supplies identity or scope.

The single-request recommendation is advisory and only accepts a bounded structured response. Provider errors and malformed responses return `ANALYSIS_UNAVAILABLE` with no fabricated confidence or approval. A failed chat still returns the existing 503 response. Prompt injection resistance is limited to server-side data scoping and sanitization; model output cannot be treated as authorization evidence. No Redis cache was added, so this patch creates no new cache isolation risk.
