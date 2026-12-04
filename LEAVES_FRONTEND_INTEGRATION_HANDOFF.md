# OFC360 Leave Management Frontend Integration Handoff

**Version:** 1.0  
**Date:** 2026-12-04  
**Backend Status:** ✅ COMPLETE - All 15 backend tests passing  
**Frontend Action Required:** ⚠️ CRITICAL - Response unwrapping fixes needed

---

## Summary of Backend Changes

| Area | Status | Frontend Impact |
|------|--------|-----------------|
| Response Contracts | ✅ Fixed (Backend) | **MUST FIX** - Unwrap `response.data` |
| Manager APIs | ✅ Implemented | New endpoints available |
| Half-Day Leaves | ✅ Implemented | New fields in request/response |
| Balance Details | ✅ New Endpoint | Optional enhancement |
| Attachments | ✅ Service Ready | API routes pending |
| Comp-Off | ✅ Service Ready | API routes pending |

---

## ⚠️ CRITICAL: Response Unwrapping (L-01, L-02, L-12)

### The Problem

**Backend returns:** `APIResponse` wrapper
```json
{
  "success": true,
  "message": "Leave balances retrieved.",
  "data": [...],  // <-- ACTUAL DATA HERE
  "meta": {...}
}
```

**Frontend currently expects:** Direct data array
```typescript
// WRONG - Current frontend code
const balances = response.data; // Returns {success, message, data, meta}

// CORRECT - Must unwrap
const balances = response.data.data; // Returns actual array
```

### Affected Endpoints

| Endpoint | Current Frontend | Required Fix |
|----------|------------------|--------------|
| `GET /api/v1/leaves/balances` | `response.data` | `response.data.data` |
| `GET /api/v1/leaves/pending` | `response.data` | `response.data.data` |
| `GET /api/v1/leaves/history` | `response.data` | `response.data.data` |
| `GET /api/v1/leaves/requests` | `response.data` | `response.data.data` |
| `GET /api/v1/manager/leaves/requests` | `response.data` | `response.data.data` |
| `GET /api/v1/manager/leaves/calendar` | `response.data` | `response.data.data` |
| `GET /api/v1/manager/leaves/history` | `response.data` | `response.data.data` |
| `POST /api/v1/leaves/apply` | `response.data` | `response.data.data` |
| `POST /api/v1/leaves/{id}/review` | `response.data` | `response.data.data` |
| `POST /api/v1/leaves/{id}/cancel` | `response.data` | `response.data.data` |

### Quick Fix Pattern

```typescript
// services/leavesApi.ts - Add response interceptor
api.interceptors.response.use((response) => {
  // Unwrap APIResponse wrapper
  if (response.data && typeof response.data === 'object' && 'success' in response.data) {
    return response.data.data; // Return unwrapped data
  }
  return response;
});

// Then all calls work as before:
const balances = await getBalances(); // Returns LeaveBalanceResponse[]
```

---

## New Features - Frontend Integration Guide

### 1. Half-Day Leave Support

#### Leave Application Form Updates

**Request Body (POST /api/v1/leaves/apply)**
```typescript
interface LeaveApplication {
  leave_type: string;           // "Sick Leave", "Casual Leave", etc.
  start_date: string;           // "2026-12-10"
  end_date: string;             // "2026-12-12"
  reason: string;               // Min 5 chars
  duration_type?: "FULL_DAY" | "HALF_DAY" | "FIRST_HALF" | "SECOND_HALF"; // Default: "FULL_DAY"
  half_day_dates?: string[];    // ["2026-12-11"] for mixed multi-day
}
```

**UI Recommendations:**
- Add duration type selector (radio/group): Full Day / Half Day / First Half / Second Half
- For multi-day: Allow per-day half-day selection (checkbox per date)
- Show calculated days preview (server computes, but show estimate)
- Validate: Half-day only allowed if `settings.allow_half_day_leave = true`

#### Response Includes Duration Info
```typescript
interface LeaveRequestResponse {
  // ... existing fields
  duration_type: "FULL_DAY" | "HALF_DAY" | "FIRST_HALF" | "SECOND_HALF";
  half_day_dates: string[] | null;
}
```

### 2. Detailed Balance Endpoint (Optional Enhancement)

**Endpoint:** `GET /api/v1/leaves/balances/detailed`

**Response:**
```typescript
interface LeaveBalanceDetailResponse {
  leave_type: string;
  opening_balance: number;
  annual_entitlement: number;
  accrued_leaves: number;
  carry_forward_balance: number;
  manual_credits: number;
  used_leaves: number;
  pending_reserved_leaves: number;
  expired_leaves: number;
  encashment_deductions: number;
  remaining_balance: number;  // Total - Used - Expired - Encashed
  available_balance: number;  // Remaining - Pending
}
```

**UI Use Case:** Detailed balance breakdown modal/tooltip

### 3. Manager Leave APIs (New)

All endpoints under `/api/v1/manager/leaves/`

| Endpoint | Purpose | UI Location |
|----------|---------|-------------|
| `GET /requests` | Team leave requests with filters | Manager dashboard → Team Requests |
| `GET /calendar` | Team calendar view | Manager dashboard → Calendar |
| `GET /history` | Team leave history | Manager dashboard → History |
| `GET /balances/{id}` | Direct report balances | Manager dashboard → Team member detail |
| `POST /{id}/review` | Approve/Reject | Manager dashboard → Pending actions |
| `GET /export` | CSV/Excel export | Manager dashboard → Export button |

**Migration:** Replace any `/api/v1/leaves/requests` calls for managers with `/api/v1/manager/leaves/requests`

### 4. Leave Attachments (Service Ready, Routes Pending)

**Service:** `LeaveAttachmentService` implemented  
**API Routes:** Need to be added to `app/api/leaves.py`

**Planned Endpoints:**
```typescript
// Upload
POST /api/v1/leaves/{leave_id}/attachments
// multipart/form-data: file, description

// List
GET /api/v1/leaves/{leave_id}/attachments

// Download
GET /api/v1/leaves/attachments/{attachment_id}/download

// Delete
DELETE /api/v1/leaves/attachments/{attachment_id}
```

**File Constraints:**
- Types: PDF, PNG, JPEG only
- Max size: 10MB
- Medical flag auto-detected from filename/description
- Medical attachments: Only owner, uploader, HR can view

### 5. Comp-Off (Service Ready, Routes Pending)

**Service:** `CompOffService` implemented  
**Planned Endpoints:**
```typescript
POST /api/v1/leaves/comp-off/credit    // Manager/HR credit
POST /api/v1/leaves/comp-off/apply     // Employee apply
GET  /api/v1/leaves/comp-off/balance   // View balance
POST /api/v1/leaves/comp-off/{id}/cancel
```

---

## Settings Integration

### Leave Settings Endpoint
```
GET /api/v1/settings/leaves     // Read (Employee+)
PUT /api/v1/settings/leaves     // Update (HR Admin only)
```

**Key Settings for Frontend:**
```typescript
interface LeaveSettings {
  leave_year_start_month: number;      // 1-12
  allow_half_day_leave: boolean;       // Enable half-day UI
  allow_negative_balance: boolean;     // Show negative balance warning
  require_manager_approval: boolean;   // Auto-approve if false
  max_consecutive_leave_days: number;  // Max range validation
  carry_forward_enabled: boolean;      // Carry-forward info
  carry_forward_limit: number;         // Max carry-forward days
  leave_encashment_enabled: boolean;   // Encashment option
}
```

**Usage:** Fetch on app load, cache, use for form validation

---

## Error Handling

### Standard Error Responses

| Code | Meaning | Frontend Action |
|------|---------|-----------------|
| 400 | Validation error, insufficient balance, overlap | Show `response.data.message` |
| 401 | Unauthenticated | Redirect to login |
| 403 | Unauthorized (role, scope, cross-tenant) | Show "Access denied" |
| 404 | Not found | Show "Not found" |
| 409 | Conflict (duplicate) | Show conflict message |
| 422 | Unprocessable | Show validation errors |
| 500 | Server error | Show generic error, log details |

### Error Response Format
```json
{
  "success": false,
  "message": "Insufficient leave balance...",
  "data": null,
  "errors": [
    {"field": "start_date", "message": "Invalid date range"}
  ]
}
```

---

## Testing Checklist

### Pre-Deployment Verification

- [ ] All leave list views load correctly (response unwrapped)
- [ ] Leave application form submits with half-day options
- [ ] Balance display shows correct available/remaining
- [ ] Manager dashboard shows team requests/calendar
- [ ] Approve/Reject actions work with proper feedback
- [ ] Cancellation works for pending/future leaves
- [ ] Error messages display correctly
- [ ] Pagination works on all list views
- [ ] Search/filter works on all list views
- [ ] Export (CSV) downloads correctly

### Edge Cases to Test

- [ ] Half-day leave on holiday/weekend
- [ ] Leave spanning year boundary
- [ ] Leave during probation period
- [ ] Leave during notice period
- [ ] Concurrent leave applications
- [ ] Retroactive approval (HR only)
- [ ] Medical attachment upload/view restrictions
- [ ] Cross-tenant access blocked (403)
- [ ] Super Admin access blocked (403)

---

## Migration from Old API

### Deprecated Endpoints (Still Work But Use New)

| Old | New | Notes |
|-----|-----|-------|
| `GET /api/v1/leaves/requests` (Manager) | `GET /api/v1/manager/leaves/requests` | Better filtering, explicit scope |
| `GET /api/v1/leaves/pending` | Same | Works for both HR/Manager |

### Breaking Changes

1. **Response unwrapping required** - All endpoints return `APIResponse` wrapper
2. **Duration type field** - New required/optional field in requests/responses
3. **Manager scope** - Strictly enforced (direct reports only)

---

## API Client Updates

### TypeScript Types (Update in `src/types/leave.ts`)

```typescript
// Add to existing types
export type LeaveDurationType = "FULL_DAY" | "HALF_DAY" | "FIRST_HALF" | "SECOND_HALF";

export interface LeaveRequestCreate {
  leave_type: string;
  start_date: string;
  end_date: string;
  total_days?: number;
  reason: string;
  duration_type?: LeaveDurationType;
  half_day_dates?: string[];
}

export interface LeaveRequestResponse {
  // ... existing
  duration_type: LeaveDurationType;
  half_day_dates: string[] | null;
}

export interface LeaveBalanceDetailResponse {
  leave_type: string;
  opening_balance: number;
  annual_entitlement: number;
  accrued_leaves: number;
  carry_forward_balance: number;
  manual_credits: number;
  used_leaves: number;
  pending_reserved_leaves: number;
  expired_leaves: number;
  encashment_deductions: number;
  remaining_balance: number;
  available_balance: number;
}
```

---

## Deployment Coordination

### Backend Deployed First ✅
- All migrations applied
- All tests passing
- APIs live

### Frontend Deploy Sequence

1. **Update API client** (response interceptor for unwrapping)
2. **Update TypeScript types**
3. **Update leave application form** (half-day support)
4. **Update balance display** (optional detailed view)
4. **Update manager dashboard** (new endpoints)
5. **Test in staging**
6. **Deploy to production**

### Rollback Plan

If issues arise:
1. Frontend can temporarily wrap responses back
2. Old API endpoints still functional
3. Feature flags for half-day/detailed balance

---

## Support Contacts

| Area | Contact |
|------|---------|
| Backend API | Senior Backend Engineer |
| Database | Database Engineer |
| Payroll Integration | Payroll Engineer |
| DevOps/Deploy | Platform Engineer |

---

## Appendix: Complete Endpoint Reference

See `LEAVES_API_MAPPING.md` for full endpoint documentation.

---

## Sign-off

**Backend Team:** ✅ READY  
**Frontend Team:** ⚠️ ACTION REQUIRED - Response unwrapping  
**QA:** ⏳ PENDING - Frontend integration testing  
**Product:** ⏳ PENDING - Feature acceptance

**Handoff Date:** 2026-12-04  
**Prepared by:** Senior Python Backend Engineer / FastAPI Architect