# OFC360 Attendance Frontend Integration Handoff

This document records the backend contract additions from A01–A21 and how the frontend (`aurix-ai-for`) integrates them while preserving A12, A13, A15, A16, and A17.

---

## 1. New Backend Endpoints & Request Contracts

### A. Issue Single-Use Face Verification Challenge (A14)
- **Endpoint:** `POST /api/v1/attendance/face/challenge`
- **Auth / Guard:** Authenticated employee/tenant user (blocks `SUPER_ADMIN` with `403`, enforces `validate_employment_eligibility`).
- **Request JSON:**
  ```json
  { "operation": "FACE_ENROLL" | "FACE_CHECK_IN" | "FACE_CHECK_OUT" | "BREAK_START" | "BREAK_END" }
  ```
- **Response (`200 OK`):**
  ```json
  {
    "success": true,
    "message": "Face verification challenge issued.",
    "data": {
      "challenge_token": "<opaque-token>",
      "challenge_id": "<uuid>",
      "nonce": "<nonce>",
      "operation": "FACE_CHECK_IN",
      "expires_at": "2026-12-05T03:00:00+00:00",
      "expires_in_seconds": 120
    },
    "error": null
  }
  ```
- **Attendance Punch Endpoints Requiring `challenge_token`:**
  - `POST /api/v1/attendance/face-enroll`
  - `POST /api/v1/attendance/face/check-in`
  - `POST /api/v1/attendance/face/check-out`
  - `POST /api/v1/attendance/break/start`
  - `POST /api/v1/attendance/break/end`

### B. HR / Admin Biometric Reset & Controlled Re-Enrollment (A08)
- **Endpoint:** `POST /api/v1/attendance/face-reset/{employee_id}`
- **Query Param:** `?authorize_re_enroll_only=true|false` (default `false` clears biometric embedding & polluted biometric `profile_photo_url`; `true` grants a 24h window in `Employee.role_metadata` for self-service `allow_re_enroll=true`).
- **RBAC:** `require_tenant_hr_admin` (`403` for employees / Super Admin without tenant scope; `404` across tenants).

---

## 2. Error Codes & Status Semantics Clients Must Handle

| HTTP Status | Error `code` / `error` | Meaning & UI Action |
|---|---|---|
| `400` | `CHALLENGE_REQUIRED` / `CHALLENGE_INVALID` / `CHALLENGE_EXPIRED` | Fetch a fresh challenge via `POST /api/v1/attendance/face/challenge` (note: do **not** blind-retry an expired/consumed token). |
| `409` | `CHALLENGE_ALREADY_USED` | Prior submission consumed the single-use token (even if face match failed); acquire a fresh challenge before next attempt. |
| `403` | `CHALLENGE_SCOPE_MISMATCH` | Challenge belongs to another user/tenant/operation; request a challenge matching the active operation. |
| `403` | `RE_ENROLLMENT_REQUIRES_HR_RESET` | Self-service `allow_re_enroll=true` attempted without prior HR reset/authorization; direct user to HR Admin. |
| `403` | `EMPLOYMENT_NOT_STARTED` / `EMPLOYEE_EXITED` / `EMPLOYEE_INACTIVE` | Employee lifecycle state disqualifies attendance (or challenge issuance) for `business_date`. |
| `403` | `UNAUTHORIZED_REMOTE_WORK` / `UNAUTHORIZED_FIELD_WORK` | Organization policy + DB employee/roster eligibility do not authorize client `work_mode`. |
| `409` | `IDEMPOTENCY_CONFLICT` / `IDEMPOTENCY_IN_PROGRESS` | Same `Idempotency-Key` reused with mutated payload (`409 conflict`) or concurrent request still executing (`409 in progress`). |
| `413` | `PAYLOAD_TOO_LARGE` | Image payload exceeds `ATTENDANCE_MAX_IMAGE_BASE64_BYTES`; surface size guidance without retrying. |
| `422` | `INVALID_LOCATION` | Malformed, boolean, or non-finite coordinate/accuracy payload. |
| `503` | `LIVENESS_MODEL_UNAVAILABLE` / `FACE_PROCESSING_TIMEOUT` / `BIOMETRIC_DECRYPTION_FAILED` / `BIOMETRIC_ENCRYPTION_FAILED` / `GEOFENCE_SETTINGS_UNAVAILABLE` | Fail-closed infrastructure unavailability; display error cleanly without assuming success. |

---

## 3. Response Additions

- `AttendanceResponse` now includes:
  - `scheduled_break_minutes: number | null`
  - `scheduled_net_hours: number | null`
- `idempotent_replay: boolean` is returned on replayed idempotent responses (top-level & inside `data`).
- `EmployeeResponse` and `EmployeeListItem` redact `biometric/` and `face_attendance/` values from `profile_photo_url` (returning `null` for polluted rows).

---

## 4. Frontend Integration Completed (`aurix-ai-for`)

- Added `requestFaceVerificationChallenge` (`POST /api/v1/attendance/face/challenge`) in `src/services/attendance/faceBiometricsApi.ts` and exported challenge types/helpers in `src/services/attendance/types.ts`, `helpers.ts`, `index.ts`.
- Wired `challengeToken` / `challenge_token` into `enrollFace`, `checkIn`, `checkOut`, `startBreak`, and `endBreak` (`src/services/attendance/punchGeofenceApi.ts`), plus dialog/page orchestration in `src/features/attendance/components/FaceAttendanceDialog.tsx` and `src/features/attendance/pages/CheckInPage.tsx`.
- Verified **57/57** Vitest tests across 6 targeted suites, **0 ESLint errors** (`94` warnings), and clean Vite production build (`34.89s`).
