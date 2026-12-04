# Exit Management RBAC Matrix

Backend implementation snapshot; verify against actual tenant assignments before release.

| Operation | Employee | Manager | HR Admin | IT Admin | Finance/Payroll | Super Admin |
|---|---|---|---|---|---|---|
| Own request submit/view/withdraw | Own authenticated request | Own only | Own only | Own only | Own only | Denied by identity/tenant checks |
| List/dashboard | No | No | Yes | Shared tenant-admin dependency currently admits IT Admin; narrow/review | No | Denied |
| Exit detail | Own case | Direct report | Tenant-scoped | Route-specific; review | Not established | Denied |
| Initiate HR exit/termination | No | No | Yes | No | No | Denied |
| Manager approval | No | Direct report/delegated | Endpoint exists, but service checks direct reporting; HR override needs resolution | No | No | Denied |
| HR approval/rejection | No | No | Yes | Shared tenant-admin dependency may admit IT Admin; review | No | Denied |
| KT/clearance/assets | Assigned workflow and role checks | Manager workflow | Tenant HR workflow | IT asset/security tasks | Finance clearance | Denied |
| FnF calculation/update | No | No | Payroll permission required | No | Payroll permissions required | Denied by payroll tenant helper |
| Payment reconciliation | No | No | Explicit permission and maker-checker | No | Explicit permission and maker-checker | Denied |
| Complete exit | No | No | Tenant admin | Shared dependency may admit IT Admin; review | No | Denied |

Super Admin was removed from exit operational allowlists and is rejected by tenant-admin/payroll helpers. Shared tenant-admin access includes IT Admin, so route permissions need least-privilege review. Manager approval route currently advertises HR access while service enforces the direct-manager relationship; clarify/repair intended HR override flow.
