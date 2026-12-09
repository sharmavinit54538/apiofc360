# OFC360 Attendance Backend — Security Report

- **Strict 4-Role RBAC:** Enforced in `app/attendance/services/access_scope.py` and all attendance routers.
- **Super Admin / Org Owner / Admin / Executive:** Explicitly denied with HTTP 403.
- **IT Admin:** Denied access to `/face/company`, `/face/team`, and `/analytics/*`.
- **Unit Verification:** `tests/attendance/test_attendance_rbac_strict.py` verifies all 4 allowed roles and 9+ denied roles.
