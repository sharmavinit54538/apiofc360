# Leave, attendance, payroll and FnF integration

L23: `app/services/leave_service.py:809` previously overwrote any existing attendance on approval. It now rejects a record without the `LEAVE_APPROVAL` marker, and cancellation deletes only records carrying that marker. A focused backend regression verifies a FACE punch cannot be replaced.

L27 remains open: `app/services/fnf_calculation_service.py:393` prefers `LeaveBalance`, while review/cancellation update `EmployeeLeavePolicy.used_days` in `app/services/leave_service.py:717,911`. The two sources can diverge. Paid and unpaid leave, half days, cross-period LOP, locked payroll arrears, future leave and FnF encashment were not tested against PostgreSQL or Payroll v2. **Financial integration acceptance is blocked.**
