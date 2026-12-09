# OFC360 Attendance Backend — API Mapping

| Endpoint | Method | Router | Auth Dependency |
|---|---|---|---|
| `/api/v1/attendance/face/check-in` | POST | `checkin.py` | `require_attendance_role` |
| `/api/v1/attendance/face/check-out` | POST | `checkout.py` | `require_attendance_role` |
| `/api/v1/attendance/face/me` | GET | `me.py` | `require_attendance_role` |
| `/api/v1/attendance/face/history` | GET | `history.py` | `require_attendance_role` |
| `/api/v1/attendance/face/team` | GET | `team.py` | `require_attendance_manager_or_hr` |
| `/api/v1/attendance/face/company` | GET | `company.py` | `require_attendance_hr_admin` |
| `/api/v1/attendance/face/analytics` | GET | `analytics.py` | `require_attendance_manager_or_hr` |
| `/api/v1/attendance/analytics/*` | GET | `analytics.py` | `require_attendance_manager_or_hr` |
| `/api/v1/attendance/geofence/verify` | POST | `geofence.py` | `require_attendance_role` |
| `/api/v1/attendance/face-status` | GET | `enrollment.py` | `require_attendance_role` |
