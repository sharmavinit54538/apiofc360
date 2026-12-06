# CI/CD deployment changes

Modified `.github/workflows/deploy-dev.yml`, `scripts/deploy_compose.sh`, `docker-compose.yml`, `docker-entrypoint.sh`, `Dockerfile`, and `app/core/readiness.py`; added repair revision `20261205140000` and safety tests.

The workflow now requires manual dispatch, serializes runs, loads existing secrets, builds/tests the image, and preserves the prior API image **before** build. It supplies `ENVIRONMENT=production` to the Compose application services. The deployment script validates production settings and that the application targets the Compose `db` service; it refuses an external database until an approved snapshot path is implemented. It waits for PostgreSQL/Redis, creates a protected custom-format `pg_dump`, verifies the archive listing, runs the locked migration helper, checks schema/revision, then replaces API followed by workers and beat. Local liveness, local readiness and public readiness must each pass within configurable bounds.

The API no longer implicitly migrates on startup. A manual `docker compose up` without the migration step will fail readiness if schema is behind. Beat has a process health check; the JD worker has a Celery health check. The self-hosted runner version was not available for verification, so `actions/checkout@v4` remains. [Checkout v5 requires runner 2.327.1 or newer](https://github.com/actions/checkout#checkout-v5); upgrade after confirming the installed runner version.

No workflow run, image build or deployment was executed here because Docker is unavailable. The backup's recoverability still requires a test restore into a disposable database before production approval.
