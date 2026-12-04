# OFC360 Leave Management API Mapping

**Version:** 1.0  
**Date:** 2026-12-04  
**Base URL:** `/api/v1`

---

## Employee Self-Service APIs

| Method | Endpoint | Description | Auth | Response |
|--------|----------|-------------|------|----------|
| GET | `/leaves/balances` | Get current employee's leave balances | Employee | `APIResponse[LeaveBalanceResponse[]]` |
| GET | `/leaves/balances/detailed` | Get comprehensive balances with all components | Employee | `APIResponse[LeaveBalanceDetailResponse[]]` |
| POST | `/leaves/apply` | Apply for leave | Employee | `APIResponse[LeaveRequestDetailResponse]` |
| GET | `/leaves/history` | Get leave history (paginated) | Employee | `APIResponse[LeaveRequestDetailResponse[]]` |
| POST | `/leaves/{leave_id}/cancel` | Cancel own leave request | Employee | `APIResponse[LeaveRequestDetailResponse]` |

---

## Manager APIs (`/manager/leaves`)

| Method | Endpoint | Description | Auth | Response |
|--------|----------|-------------|------|----------|
| GET | `/manager/leaves/requests` | Get team leave requests with filters | Manager | `APIResponse[LeaveRequestDetailResponse[]]` |
| GET | `/manager/leaves/calendar` | Get team leave calendar view | Manager | `APIResponse[LeaveRequestResponse[]]` |
| GET | `/manager/leaves/history` | Get team leave history | Manager | `APIResponse[LeaveRequestDetailResponse[]]` |
| GET | `/manager/leaves/balances/{employee_id}` | Get direct report's balances | Manager | `APIResponse[LeaveBalanceResponse[]]` |
| POST | `/manager/leaves/{leave_id}/review` | Approve/reject leave request | Manager | `APIResponse[LeaveRequestDetailResponse]` |
| GET | `/manager/leaves/export` | Export team leave data (CSV/Excel) | Manager | `APIResponse[dict]` |

---

## HR Admin APIs

| Method | Endpoint | Description | Auth | Response |
|--------|----------|-------------|------|----------|
| GET | `/leaves/pending` | Get all pending approvals | HR Admin, Manager | `APIResponse[LeaveRequestDetailResponse[]]` |
| GET | `/leaves/requests` | Get all leave requests with filters | HR Admin, Manager | `APIResponse[LeaveRequestDetailResponse[]]` |
| POST | `/leaves/{leave_id}/review` | Approve/reject leave request | HR Admin, Manager | `APIResponse[LeaveRequestDetailResponse]` |
| GET | `/leaves/employees` | List company employees | HR Admin | `APIResponse[LeaveEmployeeItem[]]` |
| GET | `/leaves/balances/{employee_id}` | Get any employee's balances | HR Admin, Manager | `APIResponse[LeaveBalanceResponse[]]` |

---

## Leave Settings APIs

| Method | Endpoint | Description | Auth | Response |
|--------|----------|-------------|------|----------|
| GET | `/settings/leaves` | Get leave settings | HR Admin, Manager, Employee | `APIResponse[dict]` |
| PUT | `/settings/leaves` | Update leave settings | HR Admin | `APIResponse[dict]` |

---

## Leave Attachment APIs (To Be Implemented)

| Method | Endpoint | Description | Auth | Response |
|--------|----------|-------------|------|----------|
| POST | `/leaves/{leave_id}/attachments` | Upload attachment | Employee, Manager, HR | `APIResponse[LeaveAttachment]` |
| GET | `/leaves/{leave_id}/attachments` | List attachments | Employee, Manager, HR | `APIResponse[LeaveAttachment[]]` |
| GET | `/leaves/attachments/{attachment_id}/download` | Download attachment | Authorized | File stream |
| DELETE | `/leaves/attachments/{attachment_id}` | Delete attachment | Owner, HR | `APIResponse[bool]` |

---

## Comp-Off APIs (Service Ready, Routes Pending)

| Method | Endpoint | Description | Auth | Response |
|--------|----------|-------------|------|----------|
| POST | `/leaves/comp-off/credit` | Credit comp-off | Manager, HR | `APIResponse[CompOffLedger]` |
| POST | `/leaves/comp-off/apply` | Apply comp-off leave | Employee | `APIResponse[CompOffLedger]` |
| GET | `/leaves/comp-off/balance` | Get comp-off balance | Employee, Manager | `APIResponse[dict]` |
| POST | `/leaves/comp-off/{id}/cancel` | Cancel comp-off | Owner, HR | `APIResponse[CompOffLedger]` |

---

## AI Leave Assistant APIs (`/ai/leave` & `/ai/leave-assistant`)

| Method | Endpoint | Description | Auth | Response |
|--------|----------|-------------|------|----------|
| GET | `/ai/leave-assistant` | Unified dashboard | All | `APIResponse[LeaveAssistantDashboardResponse]` |
| POST | `/ai/leave-assistant/eligibility` | Check leave eligibility | All | `APIResponse[LeaveEligibilityResponse]` |
| POST | `/ai/leave-assistant/chat` | Ask AI assistant | All | `APIResponse[LeaveAssistantChatResponse]` |
| GET | `/ai/leave-assistant/history` | Chat history | All | `APIResponse[LeaveChatHistoryResponse]` |
| GET | `/ai/leave/dashboard` | Leave KPIs | All | `APIResponse[LeaveDashboardResponse]` |
| GET | `/ai/leave/forecast` | Leave forecast | All | `APIResponse[LeaveForecastResponse]` |
| GET | `/ai/leave/distribution` | Leave type distribution | All | `APIResponse[LeaveDistributionResponse]` |
| GET | `/ai/leave/approval-suggestions` | Approval suggestions | Manager, HR | `APIResponse[LeaveApprovalSuggestionsResponse]` |
| GET | `/ai/leave/conflicts` | Conflict detection | Manager, HR | `APIResponse[LeaveConflictsResponse]` |
| GET | `/ai/leave/team-availability` | Team availability | Manager, HR | `APIResponse[TeamAvailabilityResponse]` |
| GET | `/ai/leave/trends` | Leave trends | All | `APIResponse[LeaveTrendsResponse]` |
| GET | `/ai/leave/analytics` | Leave analytics | All | `APIResponse[LeaveAnalyticsResponse]` |
| GET | `/ai/leave/request/{leave_request_id}` | Leave request detail | Authorized | `APIResponse[LeaveRequestDetailResponse]` |
| POST | `/ai/leave/analyze` | Analyze leave request | Manager, HR | `APIResponse[ApprovalSuggestionItem]` |
| POST | `/ai/leave/forecast` | Generate forecast | All | `APIResponse[LeaveForecastResponse]` |
| POST | `/ai/leave/generate-suggestions` | Generate suggestions | Manager, HR | `APIResponse[LeaveApprovalSuggestionsResponse]` |
| POST | `/ai/leave/detect-conflicts` | Detect conflicts | Manager, HR | `APIResponse[LeaveConflictsResponse]` |

---

## Request/Response Schemas

### LeaveRequestCreate
```json
{
  "leave_type": "Sick Leave",
  "start_date": "2026-12-10",
  "end_date": "2026-12-12",
  "total_days": 3.0,
  "reason": "Medical appointment",
  "duration_type": "FULL_DAY",
  "half_day_dates": ["2026-12-11"]
}
```

### LeaveApprovalRequest
```json
{
  "status": "APPROVED",
  "rejection_reason": "Optional, required if REJECTED"
}
```

### LeaveBalanceResponse
```json
{
  "leave_type": "Sick Leave",
  "total_days": 12.0,
  "used_days": 2.0,
  "remaining_days": 10.0
}
```

### LeaveBalanceDetailResponse
```json
{
  "leave_type": "Sick Leave",
  "opening_balance": 0.0,
  "annual_entitlement": 12.0,
  "accrued_leaves": 10.0,
  "carry_forward_balance": 2.0,
  "manual_credits": 0.0,
  "used_leaves": 5.0,
  "pending_reserved_leaves": 3.0,
  "expired_leaves": 0.0,
  "encashment_deductions": 0.0,
  "remaining_balance": 9.0,
  "available_balance": 6.0
}
```

### LeaveRequestDetailResponse
```json
{
  "id": "uuid",
  "employee_id": "uuid",
  "employee_name": "John Doe",
  "employee_code": "EMP-101",
  "department": "Engineering",
  "leave_type": "Sick Leave",
  "start_date": "2026-12-10",
  "end_date": "2026-12-12",
  "total_days": 3.0,
  "duration_type": "FULL_DAY",
  "half_day_dates": null,
  "reason": "Medical appointment",
  "status": "PENDING",
  "approved_by_id": null,
  "rejection_reason": null,
  "reviewed_by_id": null,
  "reviewed_by_name": null,
  "reviewed_at": null,
  "created_at": "2026-12-01T10:00:00Z",
  "updated_at": "2026-12-01T10:00:00Z"
}
```

### LeaveEmployeeItem
```json
{
  "id": "uuid",
  "employee_code": "EMP-101",
  "full_name": "John Doe",
  "department": "Engineering",
  "designation": "Software Engineer"
}
```

### APIResponse Wrapper
All endpoints return:
```json
{
  "success": true,
  "message": "Operation completed",
  "data": {},
  "meta": {"total": 100, "page": 1, "limit": 20},
  "errors": null
}
```

---

## Error Responses

| Code | Condition |
|------|-----------|
| 400 | Invalid input, insufficient balance, overlap, validation error |
| 401 | Unauthenticated |
| 403 | Unauthorized (wrong role, cross-tenant, self-approval, scope violation) |
| 404 | Resource not found (leave, employee, attachment) |
| 409 | Conflict (duplicate, already approved/cancelled) |
| 422 | Unprocessable (validation failed) |
| 500 | Server error |

---

## Pagination

All list endpoints support:
- `page` (default: 1, min: 1)
- `limit` (default: 20-100, max: 100)
- Response includes `meta: {total, page, limit}`

---

## Filtering & Search

Common filters:
- `status` - PENDING/APPROVED/REJECTED/CANCELLED
- `department` - Department name (partial match)
- `employee_id` - Specific employee
- `search` - Name/employee code search
- `from_date` / `to_date` - Date range (overlap)
- `q` - General search (employees endpoint)

---

## Rate Limits

- Default: 100 requests/minute per user
- Burst: 200 requests/minute
- Exceeded: 429 Too Many Requests

---

## Webhooks/Events (Internal)

| Event | Trigger | Payload |
|-------|---------|---------|
| `leave.requested` | Leave applied | leave_id, employee_id, days, type |
| `leave.approved` | Leave approved | leave_id, employee_id, days, type |
| `leave.rejected` | Leave rejected | leave_id, employee_id, reason |
| `leave.cancelled` | Leave cancelled | leave_id, employee_id, cancelled_by |
| `leave.balance.changed` | Balance updated | employee_id, leave_type, delta |

---

## Version History

| Version | Date | Changes |
|---------|------|---------|
| 1.0 | 2026-12-04 | Initial mapping after remediation |
