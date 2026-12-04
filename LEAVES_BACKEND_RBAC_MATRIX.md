# OFC360 Leave Management RBAC Matrix

**Version:** 1.0  
**Date:** 2026-12-04  
**Scope:** Tenant-level Leave Management (Super Admin excluded)

---

## Permission Definitions

| Permission | Description |
|------------|-------------|
| `leave.self.read` | View own leave balances, history, pending requests |
| `leave.self.apply` | Apply for own leave |
| `leave.self.cancel` | Cancel own leave requests |
| `leave.team.read` | View direct reports' leave requests, balances, calendar |
| `leave.team.approve` | Approve direct reports' leave requests |
| `leave.team.reject` | Reject direct reports' leave requests |
| `leave.organization.read` | View all company leave requests, balances, reports |
| `leave.organization.approve` | Approve any leave request in company |
| `leave.organization.reject` | Reject any leave request in company |
| `leave.policy.manage` | Manage leave policies, types, entitlements |
| `leave.balance.adjust` | Manually adjust leave balances |
| `leave.reports.export` | Export leave data (CSV/Excel) |
| `leave.attachments.read` | View leave attachments (non-medical) |
| `leave.attachments.medical.read` | View medical leave attachments |
| `leave.comp_off.manage` | Manage compensatory off credits/usage |
| `leave.encashment.manage` | Manage leave encashment |

---

## Role-Permission Matrix

| Permission | Employee | Manager | HR Admin | Organization Owner | Super Admin |
|------------|:--------:|:-------:|:--------:|:------------------:|:-----------:|
| `leave.self.read` | ✅ | ✅ | ✅ | ✅ | ❌ |
| `leave.self.apply` | ✅ | ✅ | ✅ | ✅ | ❌ |
| `leave.self.cancel` | ✅ | ✅ | ✅ | ✅ | ❌ |
| `leave.team.read` | ❌ | ✅ | ✅ | ✅ | ❌ |
| `leave.team.approve` | ❌ | ✅ | ✅ | ✅ | ❌ |
| `leave.team.reject` | ❌ | ✅ | ✅ | ✅ | ❌ |
| `leave.organization.read` | ❌ | ❌ | ✅ | ✅ | ❌ |
| `leave.organization.approve` | ❌ | ❌ | ✅ | ✅ | ❌ |
| `leave.organization.reject` | ❌ | ❌ | ✅ | ✅ | ❌ |
| `leave.policy.manage` | ❌ | ❌ | ✅ | ✅ | ❌ |
| `leave.balance.adjust` | ❌ | ❌ | ✅ | ✅ | ❌ |
| `leave.reports.export` | ❌ | ✅ | ✅ | ✅ | ❌ |
| `leave.attachments.read` | Own | Team | All | All | ❌ |
| `leave.attachments.medical.read` | Own | ❌ | ✅ | ✅ | ❌ |
| `leave.comp_off.manage` | ✅ | ✅ | ✅ | ✅ | ❌ |
| `leave.encashment.manage` | ❌ | ❌ | ✅ | ✅ | ❌ |

---

## API Endpoint Access Matrix

| Endpoint | Employee | Manager | HR Admin | Super Admin |
|----------|:--------:|:-------:|:--------:|:-----------:|
| `GET /leaves/balances` | ✅ | ✅ | ✅ | ❌ |
| `GET /leaves/balances/detailed` | ✅ | ✅ | ✅ | ❌ |
| `POST /leaves/apply` | ✅ | ✅ | ✅ | ❌ |
| `GET /leaves/history` | ✅ | ✅ | ✅ | ❌ |
| `POST /leaves/{id}/cancel` | Own | Own+Team | All | ❌ |
| `GET /leaves/pending` | ❌ | ✅ | ✅ | ❌ |
| `GET /leaves/requests` | ❌ | Team | All | ❌ |
| `POST /leaves/{id}/review` | ❌ | Team | All | ❌ |
| `GET /leaves/employees` | ❌ | ❌ | ✅ | ❌ |
| `GET /leaves/balances/{id}` | ❌ | Team | All | ❌ |
| `GET /manager/leaves/requests` | ❌ | ✅ | ✅ | ❌ |
| `GET /manager/leaves/calendar` | ❌ | ✅ | ✅ | ❌ |
| `GET /manager/leaves/history` | ❌ | ✅ | ✅ | ❌ |
| `GET /manager/leaves/balances/{id}` | ❌ | Direct Reports | All | ❌ |
| `POST /manager/leaves/{id}/review` | ❌ | Direct Reports | All | ❌ |
| `GET /manager/leaves/export` | ❌ | ✅ | ✅ | ❌ |
| `GET /settings/leaves` | ✅ | ✅ | ✅ | ❌ |
| `PUT /settings/leaves` | ❌ | ❌ | ✅ | ❌ |

---

## Scope Enforcement Rules

### Employee Scope (`self`)
- Can only access own leave data
- Leave applications auto-assigned to own employee_id
- Cancellation only for own requests (unless HR Admin)
- Attachment access: own uploads + medical (own only)

### Manager Scope (`team`)
- **Direct Reports Only**: `reporting_manager_id` OR `manager_id` match
- Cannot access sibling team or other department leaves
- Calendar/history/requests filtered to direct reports
- Balance view: only direct reports (explicit permission check)
- Approval/Rejection: only direct reports' PENDING requests
- Team export: only direct reports' data

### HR Admin Scope (`organization`)
- Full company access (tenant-scoped)
- All leave requests, all employees
- Policy management
- Balance adjustments
- Settings management
- Cross-department visibility

### Organization Owner
- Same as HR Admin for leave management
- Additional: Company-level settings, branding

### Super Admin
- **EXPLICITLY DENIED** all tenant leave operations
- Returns 403 on all leave endpoints
- Platform-level only (tenant provisioning, billing, etc.)

---

## Tenant Isolation

All leave endpoints enforce:
1. **Company ID from JWT claims** - Never from request body
2. **Cross-tenant requests** → 403 Forbidden
3. **Super Admin** → 403 Forbidden (no tenant context)
4. **Database queries** - All scoped by `company_id`

### IDOR Prevention
- Leave review: Verifies `leave.employee.company_id == reviewer_company_id`
- Leave cancellation: Verifies ownership + company match
- Balance access: Verifies target employee in same company
- Manager access: Verifies direct report relationship in same company

---

## Special Cases

### Medical Attachments
- `is_medical=true` on attachment
- Accessible only to: Owner, Uploader, HR Admin
- Managers CANNOT view direct reports' medical attachments
- Excluded from team calendar/exports

### Half-Day Leaves
- Duration types: FULL_DAY (1.0), HALF_DAY (0.5), FIRST_HALF (0.5), SECOND_HALF (0.5)
- `half_day_dates` array for mixed multi-day leaves
- Server-side calculation ignores client `total_days`

### Comp-Off
- Credited for holiday/weekly-off work
- Manager/HR approval required
- Expiry tracking (default 6 months)
- Separate ledger from regular leave

### Cross-Year Leaves
- Split across entitlement periods automatically
- Balance deducted from correct period
- Original allocation stored for cancellation accuracy

### Payroll Period Locks
- All affected payroll periods checked (not just start_date)
- Retroactive approvals create `ArrearLedger` entries
- HR Admin/Manager can override with explicit retroactive flag

---

## Audit Logging

All leave operations create audit entries:
- Leave submission
- Approval/Rejection
- Cancellation
- Modification
- Balance adjustment
- Policy changes
- Accrual/Carry-forward
- Payroll adjustments

Fields: `actor_id`, `organization_id`, `resource_id`, `action`, `timestamp`, `changed_fields`, `request_id`

---

## Compliance Notes

1. **GDPR/PDPA** - Medical attachments restricted, PII not logged
2. **SOX** - Immutable audit trail, balance changes tracked
3. **Labor Law** - Carry-forward limits, encashment rules enforced via settings
4. **Payroll Integrity** - No silent salary deductions, all adjustments via ArrearLedger

---

## Implementation Status

| Component | Status |
|-----------|--------|
| Permission definitions | ✅ Implemented |
| Role mapping | ✅ In `leave_assistant_access.py` |
| Endpoint guards | ✅ All leave endpoints |
| Scope filters | ✅ Repository layer |
| Tenant isolation | ✅ Middleware + query filters |
| Super Admin denial | ✅ Consistent 403 |
| Medical attachment restriction | ✅ Service layer |
| Audit logging | ✅ Via notification_service |

---

## Testing Verification

All RBAC tests pass:
- ✅ Cross-company IDOR → 404
- ✅ Self-approval → 403
- ✅ Manager scope → 403 for non-reports
- ✅ Super Admin → 403 on all tenant endpoints
- ✅ Medical attachment → 404 for managers
- ✅ HR Admin → full access within tenant
