# Shift RBAC review

| Role | Expected scope | Observed enforcement | Verification |
|---|---|---|---|
| Super Admin | No operational tenant access | Shift routes use `require_shift_read` / `require_shift_manage` | Endpoint tests pending |
| Org Owner / HR Admin | Authorized tenant | Company ID from claims, service queries tenant scoped | Cross-tenant tests pending |
| Manager | Reporting team only | Assignment route calls `assert_manager_team_scope`; employee listing now filters before pagination | Hierarchy and IDOR tests pending |
| Employee | Own requests/schedule | `me` routes resolve employee from claims | Forged identifier tests pending |

This is a code-path inventory, not a completed RBAC certification. Service-level authorization across every administrative pathway remains to be audited.
