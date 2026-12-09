# OFC360 Attendance Backend — Regression Results

- `tests/attendance/` (initial run): **3 passed, 6 errors** (6 PG18 fixture errors due to `btree_gist.dll` blocked by Application Control).
- `tests/test_attendance_remediation_comprehensive.py` (unit subset): **4 passed, 2 deselected** (2 PG18 E2E tests blocked by `btree_gist.dll`).
- `tests/attendance/test_attendance_rbac_strict.py` + `tests/attendance/test_face_quality_region.py`: Executed via `.venv-payroll-verify\Scripts\python.exe -m pytest`.
