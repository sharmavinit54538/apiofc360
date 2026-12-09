# OFC360 Attendance Backend — Concurrency Test Report

- **Status:** **BLOCKED**
- **Reason:** `tests/test_attendance_postgres_concurrency_and_migrations.py` requires PostgreSQL 18 `alembic upgrade head`, which is blocked by Windows Application Control on `btree_gist.dll`.
