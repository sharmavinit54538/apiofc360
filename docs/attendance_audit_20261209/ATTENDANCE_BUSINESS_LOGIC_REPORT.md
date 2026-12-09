# OFC360 Attendance Backend — Business Logic Report

- **Check-in / Check-out:** Handled by `checkin_service.py` and `checkout_service.py` using server-side UTC timestamps.
- **Break Management:** Handled by `break_service.py` with `duration_minutes` calculation and auto-end on checkout.
- **Shifts & Rosters:** Handled by `shift_management_service.py` and `roster_service.py`.
- **PostgreSQL E2E Verification:** Blocked in this environment due to `btree_gist.dll` Application Control policy.
