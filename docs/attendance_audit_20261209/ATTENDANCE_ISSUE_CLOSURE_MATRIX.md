# OFC360 Attendance Backend — Issue Closure Matrix

| ID | Category | Description | Status | Evidence / File |
|---|---|---|---|---|
| A01–A19 | E2E Matrix | PostgreSQL 18 E2E remediation matrix | **BLOCKED** | `tests/test_attendance_remediation_comprehensive.py` (blocked by `btree_gist.dll` App Control) |
| A20 | Face Worker | Non-blocking face worker and timeout | **PASSED** | `tests/test_attendance_remediation_comprehensive.py` (4 unit tests passed) |
| RBAC-01 | RBAC | `HR_ROLES` included `hr_manager`, `admin`, `company_admin`, `org_owner` | **FIXED** | `app/attendance/services/access_scope.py` |
| RBAC-02 | RBAC | `/face/company` used `require_tenant_admin` (allowed `it_admin`, `admin`, `company_admin`) | **FIXED** | `app/attendance/routers/company.py` |
| RBAC-03 | RBAC | `/face/team` and `/analytics/*` used `require_tenant_admin_or_manager` (allowed `it_admin`, `executive`) | **FIXED** | `app/attendance/routers/team.py`, `app/attendance/routers/analytics.py` |
| RBAC-04 | RBAC | Self-service routers used `get_current_user_claims` without strict 4-role guard | **FIXED** | `breaks.py`, `checkin.py`, `checkout.py`, `enrollment.py`, `geofence.py`, `history.py`, `me.py` |
| ENV-01 | Environment | `btree_gist.dll` blocked by Windows Application Control; no WSL/Docker | **OPEN (BLOCKER)** | `alembic upgrade head` failed with `UndefinedFileError` |
