# Exit Management RBAC Matrix

Authorization is enforced in API dependencies and service-level tenant/ownership checks. UI hiding alone is not a security boundary.

| Action | Employee | Manager | HR Admin | IT Admin | Finance/Payroll | Super Admin |
|---|---|---|---|---|---|---|
| Own resignation, own case | Own only | Own only | Own only | Own only | Own only | Denied |
| List/dashboard and HR initiated exit | Denied | Denied | Allowed in tenant | Denied | Denied | Denied |
| Manager approval / KT | Denied | Direct reports | HR routes only where explicitly permitted; direct report relationship remains enforced on manager action | Denied | Denied | Denied |
| HR decision / notice / interview / documents / completion | Denied | Denied | Allowed in tenant | Denied | Denied | Denied |
| Asset and IT/security clearance | Own return flow only | Assigned workflow | Tenant exit workflow as granted | IT/security task only | Denied | Denied |
| FnF read/manage/approve | Denied | Denied | Only with configured payroll grant | Denied | Only with matching payroll grant | Denied |
| Payment reconciliation | Denied | Denied | Only with explicit reconciliation permission | Denied | Only with explicit reconciliation permission | Denied |
| Finance clearance | Denied | Denied | Only if separately granted | Denied | Finance/Payroll role per policy | Denied |

Super Admin remains blocked from operational tenant resources, including asset inventory, Exit cases, and payroll settlement operations. Regression evidence: Exit suite 46 passed; asset release security suite 12 passed, including a direct Super Admin denial check. Auth lifecycle suite 7 passed.

Settlement write permissions are supplied by Payroll V2 permission helpers; validate actual organization grants when configuring tenants. Review route-level declarations in `app/api/exits.py` and payroll permissions before release. Tenant isolation and direct-report checks remain enforced server side.
