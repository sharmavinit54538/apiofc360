# L02 root cause analysis

Status: **PARTIALLY FIXED** (7 December 2026).

`app/services/leave_service.py` (current lines 518–522) checks `check_leave_overlap` before creating the pending row (line 543). The check in `app/repositories/leave_repository.py` (line 144) was an ordinary read; two transactions could both observe no row. The old query also treated any shared calendar date as a conflict, including complementary first and second half days. The policy lock in `app/services/leave_service.py` (line 525) serialized balance checks for one leave type, but different leave types lock different policy rows. `app/models/leave.py` (line 23) had no database overlap constraint. The existing `EmployeeLeavePolicy.used_days` plus the sum of pending requests (service lines 534–536) is the reservation calculation; there is no separate reservation ledger.

The `assert_leave_unowned` financial ownership guard now takes the employee row lock before the overlap and pending balance reads. That guard was already in the application flow; the new constraint makes overlap protection independent of the API worker. These causes were verified by code inspection. A simultaneous request reproduction has **not** been executed because the configured database is named `equnixsphere_prod`; no isolated PostgreSQL database was provided.

Other observed risks: policy selection uses the start date for a request that can span policy years; the legacy `HALF_DAY` and `half_day_dates` formats do not encode a half-day side; approval and cancellation have request row locks but no mutation idempotency key. These remain open.
