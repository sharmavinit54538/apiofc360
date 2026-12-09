# OFC360 Attendance Backend — Database Migration Report

- **Alembic Head:** `3fb42e931239 (head)` (single head verified via `python -m alembic heads`).
- **Fresh Migration Test (`alembic upgrade head` on PG18):** **FAILED** with `asyncpg.exceptions.UndefinedFileError: could not load library "C:/Program Files/PostgreSQL/18/lib/btree_gist.dll": An Application Control policy has blocked this file.`
- **Action Required:** Execute `alembic upgrade head` and `alembic downgrade` verification in an isolated Linux environment with PostgreSQL 18 + `btree_gist`.
