# Validation results (2026-12-05)

| Check | Actual result |
| --- | --- |
| Alembic heads | One new head: `20261205140000` |
| Alembic current (configured local DB) | `20261205130000` (not upgraded) |
| Alembic check | Failed: extensive non-table model/schema differences |
| Read-only schema inspection (configured local DB) | Revision matches; 0 missing tables, 0 missing columns |
| `pytest tests/test_schema_repair_migration.py tests/test_alembic_single_head.py tests/test_migrations_match_models.py` | 6 passed, 1 skipped |
| Repair migration no-op dry run against configured local PostgreSQL | Passed inside a rolled-back transaction; no migration revision applied |
| `python -m compileall -q app alembic scripts` | Passed |
| YAML parsing | Passed |
| `git diff --check` | Passed |
| Bash syntax | Not verified: Git Bash failed to start in this Windows environment |
| Docker build / disposable PostgreSQL / production readiness / Celery / rollback | Not run: Docker unavailable and production connection not provided |

The exact two production table names, backup restore test, and a successful authorized deployment remain outstanding. A forward-only guarded repair migration was added, but it has not been applied to production. No production data or secrets were changed by this investigation. Repository commits and remote branch state changed concurrently during this work; no push or deployment command was run by this investigation.
