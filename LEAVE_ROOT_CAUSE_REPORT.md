# Leave zero balance root cause

The observed zero display has two confirmed code causes: L01, double response unwrapping in `C:/Users/Dell/OneDrive/Desktop/medical/aurix-ai-for/src/services/leavesApi.ts:57`, and L24, the Apply dialog's previous hardcoded type and zero fallback. The backend's previous basic balance response also omitted pending and available amounts (L04, `app/services/leave_service.py:395`). These are fixed in code and covered by 43 targeted frontend tests and 24 targeted backend tests.

Missing employee allocation is a separate unresolved cause (L21). `app/services/employee_service.py:618` and other creation paths do not create `EmployeeLeavePolicy` from `app/models/onboarding.py:84`. A legitimate zero balance must remain zero; no blanket credit or production repair was applied. Synthetic PostgreSQL reproduction and production-safe reconciliation remain required. See [master issue register](LEAVE_MASTER_REMEDIATION_REPORT.md).
