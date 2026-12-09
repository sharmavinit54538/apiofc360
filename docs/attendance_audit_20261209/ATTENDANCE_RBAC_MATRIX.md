# OFC360 Attendance Backend — RBAC Matrix

## Allowed Roles (Strictly 4)
1. `employee`
2. `manager`
3. `hr_admin`
4. `it_admin`

## Explicitly Denied Roles (HTTP 403)
- `super_admin`
- `organization_owner` / `org_owner`
- `admin` / `company_admin`
- `executive`
- `intern` / all other roles

## Enforcement Dependencies (`app/attendance/services/access_scope.py`)
- `require_attendance_role`: Permits only the 4 canonical roles.
- `require_attendance_hr_admin`: Permits only `hr_admin`.
- `require_attendance_manager_or_hr`: Permits only `manager` and `hr_admin`.
- `require_attendance_it_admin`: Permits only `it_admin`.
