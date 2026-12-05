# Health check behavior

`/health/live` remains process-only. `/health/ready` and `/health` share readiness logic requiring database connectivity, ORM table/column completeness, matching Alembic revisions, and Redis when production or Celery is enabled. Redis and database failures return 503; readiness reevaluates on each request, so transient failures can recover without a restart.

The readiness code now records missing object names and revision mismatches in internal logs while public endpoints expose only status/counts. The API Compose health check uses `/health/ready`; the image-level lightweight liveness probe remains available. Deployment probes both local endpoints separately and the public reverse-proxy endpoint. Defaults are 30 attempts, 5-second interval and 10-second request timeout.

Local read-only schema inspection passed with 0 missing tables and 0 missing columns. HTTP probes against production were not run.
