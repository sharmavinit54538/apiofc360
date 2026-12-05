# Existing employee leave balance reconciliation

**No repair was executed.** L21 and L27 remain open. Organization `LeavePolicy` (`app/models/onboarding.py:84`) has no effective date, version, eligibility or pro rata method. `EmployeeLeavePolicy` and `LeaveBalance` have no common allocation provenance. A repair command that credits missing employees from today's company policy could change historical entitlements and legitimate zero balances.

Required implementation before an authorized `--apply` command: tenant and employee scope, policy version snapshot, effective date and eligibility rules, preview of each proposed credit/debit, immutable audit event, transaction and duplicate protection, before/after comparison, and compensating adjustment. Until then, **there is no safe apply command**. An organization-specific read-only audit may be performed through a disposable database copy; no production reconciliation is authorized by this report.
