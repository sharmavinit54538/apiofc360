# OFC360 Attendance Backend — Analytics Report

- **Implementation:** `app/attendance/services/analytics_service.py` uses real SQLAlchemy aggregations (`func.avg`, `func.count`, `func.coalesce`) with zero-division guards (`if total > 0 else 0.0`).
- **RBAC:** `app/attendance/routers/analytics.py` now enforces `require_attendance_manager_or_hr` (denying `it_admin`, `employee`, `executive`, `admin`, `org_owner`, `super_admin`).
- **Live DB Reconciliation:** Blocked by `btree_gist.dll` Application Control policy.
