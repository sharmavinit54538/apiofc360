# Database schema drift

- Local configured PostgreSQL before the new revision: Alembic `20261205130000`, then-expected `20261205130000`; missing tables 0, missing columns 0 (read-only inspection, 2026-12-05). The new intended head is `20261205140000`.
- Production log: missing tables 2, missing columns 0. **Names unknown** because the log only recorded counts and production database access was not available in this workspace.
- `app/core/readiness.py` now logs exact missing table and column names and revisions internally. The public health response retains counts/status only.

For the December 5 incident, the 13:39:44 UTC message and 12 retries identify the pre-repair workflow. To obtain current evidence, select the reviewed `dev` ref in **Deploy Dev Server**, enable `inspect_only`, and start a fresh manual run. The **Inspect candidate schema against deployment database** step prints the revision and missing object names. This mode uses a separate candidate image tag and skips deployment. Check the names against migration history and backups before approving a repair. Recreating a table cannot recover historical rows.

Alternatively, run the diagnostic in the new API image against the verified production connection:

```bash
docker compose run --rm --no-deps -e RUN_MIGRATIONS=false api python -c 'import asyncio; from app.db.database import engine; from app.core.readiness import inspect_schema_drift; print(asyncio.run(inspect_schema_drift(engine)))'
```

Restrict the output to operator logs. The repair revision logs the actual absent table names and creates at most two registered tables. Check whether the database was stamped despite an unapplied migration; never stamp to hide drift. The diagnostic above performs no DDL.
