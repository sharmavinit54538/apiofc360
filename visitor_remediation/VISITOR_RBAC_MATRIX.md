# Visitor RBAC matrix

| Actor | Read/create/update/cancel | Check-in/out |
|---|---|---|
| Tenant owner, HR admin | Tenant-wide | Tenant-wide |
| Employee, manager | Own hosted visits | Denied unless explicit action permission |
| Reception/security | Explicit `visitors:<action>` claim | Explicit `visitors:<action>` claim |
| Platform super admin | Denied | Denied |
| Unknown role | Denied | Denied |

Location scope and database permission resolution remain open.
