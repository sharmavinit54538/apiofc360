# OFC360 Leave-Attendance-Payroll Integration Report

**Version:** 1.0  
**Date:** 2026-12-04  
**Services:** `LeaveService`, `ArrearService`, `PayrollService`, Attendance models

---

## Architecture Overview

```
┌─────────────┐     ┌─────────────┐     ┌─────────────┐
│   Leave     │────▶│ Attendance  │────▶│   Payroll   │
│  Service    │     │  Service    │     │  Service    │
└─────────────┘     └─────────────┘     └─────────────┘
       │                   │                   │
       ▼                   ▼                   ▼
┌─────────────┐     ┌─────────────┐     ┌─────────────┐
│ Leave       │     │ Attendance  │     │ Arrear      │
│ Requests    │     │ Records     │     │ Ledger      │
└─────────────┘     └─────────────┘     └─────────────┘
```

---

## Leave → Attendance Sync

### On Leave Approval (`_sync_attendance_for_approved_leave`)

```python
for each date in leave_range:
    existing = get_attendance(employee_id, date)
    if existing:
        # Update existing
        existing.status = leave_type (or "LOP"/"Half Day Leave")
        existing.attendance_state = CORRECTED
        existing.notes = f"Leave approved: {leave_type}"
    else:
        # Create new
        Attendance(
            employee_id=leave.employee_id,
            company_id=emp.company_id,
            date=current_date,
            check_in_time=date midnight,
            status=leave_type / "LOP" / "Half Day Leave",
            attendance_state=CORRECTED,
            verified=True,
            punch_verified_by="LEAVE_APPROVAL"
        )
```

### Status Mapping

| Leave Type | Attendance Status | Payroll Impact |
|------------|-------------------|----------------|
| Sick Leave | "Sick Leave" | Paid (no LOP) |
| Casual Leave | "Casual Leave" | Paid (no LOP) |
| Vacation Leave | "Vacation Leave" | Paid (no LOP) |
| Unpaid Leave / LOP | "LOP" | Unpaid → LOP deduction |
| Half Day (any) | "Half Day Leave" | 0.5 day paid/unpaid |
| Comp-Off | "Comp-Off" | Paid |

### On Leave Cancellation (`_reverse_attendance_for_cancelled_leave`)

```python
for each date in leave_range:
    existing = get_attendance(employee_id, date)
    if existing and "Leave approved" in existing.notes:
        existing.status = "Absent"
        existing.attendance_state = "CORRECTED"
        existing.notes = f"Leave cancelled: {leave_type}"
```

---

## Leave → Payroll Integration

### Arrear Ledger Creation

On **retroactive approval** (leave in locked payroll period):
```python
await ArrearService.create_arrear(
    employee_id=leave.employee_id,
    company_id=reviewer_company_id,
    source_period_id=period.id,  # Locked period
    arrear_type="LEAVE_REVERSAL",
    delta_days=-leave.total_days,  # Negative = recovery
    calculation_json={
        "leave_request_id": str(leave.id),
        "leave_days": str(leave.total_days),
        "direction": "RECOVERY"
    },
    created_by=reviewer_user_id
)
```

On **cancellation of approved leave** (historical):
```python
await ArrearService.create_arrear(
    employee_id=leave.employee_id,
    company_id=caller_company_id,
    arrear_type="LEAVE_REVERSAL",
    delta_days=leave.total_days,  # Positive = restoration
    calculation_json={
        "leave_request_id": str(leave.id),
        "leave_days": str(leave.total_days),
        "direction": "RESTORATION",
        "cancelled": True
    },
    created_by=caller_user_id
)
```

### Arrear Types

| Type | Description | Delta Sign | Payroll Impact |
|------|-------------|------------|----------------|
| `LEAVE_REVERSAL` (RECOVERY) | Retroactive approval reduces paid salary | Negative | Deducted next open period |
| `LEAVE_REVERSAL` (RESTORATION) | Cancellation restores balance | Positive | Added next open period |
| `ATTENDANCE_RETRO` | Attendance correction | ± | Adjusted next open period |
| `SALARY_REVISION` | Salary structure change | ± | Adjusted next open period |

### Payroll Period Validation

```python
# Checks ALL affected periods, not just start_date
await self.validate_payroll_periods_not_locked(
    company_id, leave.start_date, leave.end_date, actor_role
)

# Finds all PayrollPeriods overlapping leave range
periods = await self.check_all_affected_payroll_periods(company_id, start_date, end_date)
```

### LOP (Loss of Pay) Calculation

Unpaid leave creates "LOP" attendance status:
1. Leave approved with type "Unpaid Leave"
2. Attendance record created with `status="LOP"`
3. Payroll engine reads attendance → calculates LOP days
4. LOP deduction = `basic_salary * (lop_days / total_days_in_month)`

**Half-Day Unpaid Leave:**
- Duration: 0.5 days
- Attendance status: "Half Day Leave" (or "LOP" if configured)
- Payroll: 0.5 × daily rate deduction

---

## Deduplication Strategy

### Attendance + Leave Double Deduction Prevention

```python
# In PayrollService._process_pay_cycle:
# 1. LOP days from attendance (including leave-synced LOP)
# 2. Leave days NOT double-counted because:
#    - Leave creates attendance record
#    - Payroll reads attendance ONLY
#    - No separate leave deduction
```

### Idempotency Keys

| Operation | Dedupe Key |
|-----------|------------|
| Leave requested notification | `leave:{id}:requested` |
| Leave approved notification | `leave:{id}:approved` |
| Leave rejected notification | `leave:{id}:rejected` |
| Arrear creation | `leave:{id}:arrear:{type}` |
| Attendance sync | N/A (UPSERT on employee_id + date) |

---

## Attendance Record Details

### Model: `app/attendance/models/attendance.py`

```python
class Attendance(Base):
    employee_id: UUID
    company_id: UUID
    date: Date
    check_in_time: DateTime
    check_out_time: DateTime (nullable)
    status: String  # "Present", "Absent", "LOP", "Sick Leave", "Half Day Leave", etc.
    attendance_state: Enum  # CHECKED_IN, CHECKED_OUT, CORRECTED, etc.
    verified: Boolean
    punch_verified_by: String  # "FACE", "LEAVE_APPROVAL", "HR_CORRECTION"
    notes: String
    working_hours: Float
    is_late: Boolean
    late_minutes: Integer
    is_off_day_work: Boolean
    is_holiday_work: Boolean
    overtime_hours: Float
```

### Leave-Originated Attendance Records

| Field | Value |
|-------|-------|
| `status` | Leave type / "LOP" / "Half Day Leave" |
| `attendance_state` | `CORRECTED` |
| `verified` | `True` |
| `punch_verified_by` | `"LEAVE_APPROVAL"` |
| `notes` | `"Leave approved: {type} ({days} days)"` |
| `check_in_time` | Midnight of leave date |

---

## Payroll Engine Integration

### PayrollService Input Sources

1. **Attendance Records** (primary) - includes leave-synced records
2. **Overtime Entries** - separate
3. **Bonus/Reimbursement** - separate
4. **Arrear Ledger** - retroactive adjustments

### LOP Calculation Flow

```python
# In PayrollService._process_pay_cycle:
att_input = attendance_inputs_map.get(emp.id)
lop_days = Decimal(str(att_input.lop_days))  # Includes leave-synced LOP

# Daily rate = monthly_gross / total_days_in_month
# LOP deduction = daily_rate * lop_days
paid_days = max(0, total_days - lop_days)
ratio = paid_days / total_days

# All components prorated by ratio
basic = basic_monthly * ratio
# ... other components
lop_deduction = basic_monthly * (lop_days / total_days)
```

### Payroll Period Lock Handling

```python
# Leave approval in locked period:
period = await assert_attendance_period_editable(
    session, company_id, leave.start_date,
    action="review leave for a closed payroll period",
    allow_retroactive=True, actor_role=reviewer_role
)
retroactive = attendance_period_block_reason(period) is not None

if retroactive:
    # Creates arrear instead of modifying locked period
    await ArrearService.create_arrear(...)
```

---

## Cancellation & Payroll

### Future Leave Cancellation
- Refunds `policy.used_days`
- Reverses attendance (marks "Absent")
- No payroll impact (period not yet processed)

### Historical Leave Cancellation
- Refunds `policy.used_days`
- Reverses attendance
- Creates `ArrearLedger` with `direction="RESTORATION"`
- Applied in next open payroll period

### Payroll Already Processed
- Creates arrear for next open period
- Never modifies closed/finalized payroll
- Arrear applied automatically in next payroll run

---

## Concurrency & Consistency

### Database Locks
- `FOR UPDATE` on `EmployeeLeavePolicy` during approval/cancellation
- `FOR UPDATE` on `LeaveBalance` during deduction
- `FOR UPDATE` on `LeaveRequest` during review

### Transaction Boundaries

| Operation | Transaction Scope |
|-----------|-------------------|
| Apply leave | Create request + notify |
| Approve leave | Lock policy + verify balance + deduct + attendance sync + arrear + notify |
| Reject leave | Update status + notify |
| Cancel leave | Lock policy + refund + attendance reverse + arrear + notify |

All operations are atomic within a single database transaction.

---

## Error Handling & Rollback

### Failure Scenarios

| Failure Point | Rollback Behavior |
|---------------|-------------------|
| Notification send fails | Logged warning, transaction commits |
| Attendance sync fails | Full rollback (FOR UPDATE held) |
| Arrear creation fails | Full rollback |
| Balance deduction fails | Full rollback (insufficient balance) |

### Partial Failure Recovery

- Notifications are fire-and-forget (logged only)
- Core data changes in same transaction
- Idempotent operations can be retried safely

---

## Testing Verification

### Integration Test Coverage

| Scenario | Verified |
|----------|----------|
| Approved leave → Attendance record created | ✅ |
| Unpaid leave → LOP attendance status | ✅ |
| Half-day leave → Half Day Leave status | ✅ |
| Retroactive approval → Arrear created | ✅ |
| Leave cancellation → Attendance reversed | ✅ |
| Historical cancellation → Arrear restoration | ✅ |
| Payroll period lock → Arrear instead of direct mod | ✅ |
| Double deduction prevention | ✅ |
| Concurrent approval + cancellation | ✅ |

---

## Configuration

### Company Settings (via `LeaveSettings`)

| Setting | Payroll Impact |
|---------|----------------|
| `allow_negative_balance` | Allows over-deduction in payroll |
| `carry_forward_enabled` | Affects balance available for LOP |
| `leave_encashment_enabled` | Enables encashment arrears |
| `max_consecutive_leave_days` | Limits leave range for payroll calc |

### Payroll Settings (via `StatutoryComplianceConfig`)

| Setting | Leave Impact |
|---------|--------------|
| `lop_basis` | "CALENDAR_DAYS" or "WORKING_DAYS" |
| `pf_on_full_basic` | Affects basic for LOP calc |
| `employee_pf_rate` | PF on LOP deduction |

---

## Monitoring & Alerts

### Key Metrics

| Metric | Alert Threshold |
|---------|-----------------|
| Pending leave > 48h | Manager notification |
| Retroactive approvals > 5/day | HR review |
| Arrear backlog > 10 | Payroll team alert |
| Attendance sync failures | Immediate alert |

### Audit Trail

All leave-payroll interactions logged:
- `leave.approved` → attendance created + arrear if retroactive
- `leave.cancelled` → attendance reversed + arrear if historical
- `balance.adjusted` → manual adjustment reason
- `arrear.applied` → period, amount, source leave

---

## Future Enhancements

1. **Real-time leave balance in payroll preview**
2. **Automatic LOP reversal on leave cancellation before payroll lock**
3. **Leave encashment integration with Full & Final settlement**
4. **Multi-country payroll rule support for leave**
5. **Leave balance forecasting in payroll budget planning**
