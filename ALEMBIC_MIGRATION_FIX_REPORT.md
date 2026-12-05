# Alembic migration assessment

`alembic heads` reports one head: `20261205130000`. `alembic current` on the configured local database reports the same revision. `alembic branches` shows historical branches that merge into this head. `alembic check` **fails** on the configured local database with extensive type, default, nullability, index and other differences, despite no missing ORM tables or columns. This wider drift needs separate review; blind autogeneration would risk data loss.

No new migration was created because the two production table names and revision are unavailable. Creating a migration for guessed tables would risk corrupting a live database. `scripts/run_migrations.py` already uses a PostgreSQL advisory lock and propagates Alembic errors; the deployment now invokes it explicitly before replacing containers. Existing migration files were not rewritten or stamped.

The baseline `0001` is a placeholder; subsequent migrations create actual tables. The static model registry includes 401 tables. The configured local schema passes the repository's table and column readiness check. Fresh, previous-revision and sanitized production-like migrations remain unverified here because Docker is unavailable and no disposable PostgreSQL instance was provisioned.
