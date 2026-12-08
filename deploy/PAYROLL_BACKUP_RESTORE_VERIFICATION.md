# OFC360 Payroll — Backup, Restore & Application Startup Verification

- **Application Startup (`uvicorn app.main:app` against migrated PG18 + Redis7):**
  - `/health` & `/health/ready`: `200 OK` -> `{"ready":true,"database":true,"schema":true,"redis":true,"celery_broker":true,"schema_drift":false,"database_revisions":["20261207100002"],"expected_revisions":["20261207100002"]}`
  - `/openapi.json` (`ENABLE_DOCS=true`): OpenAPI `3.1.0`, `2014` total paths, `447` payroll paths, `53` bank/payment paths.
- **Backup & Restore Rehearsal (`pg_dump -Fc` -> `pg_restore` into `payroll_verify_restore_test`):**
  - Original DB (`payroll_verify_f0d28ca51a70`): `alembic_version=20261207100002`, `payroll_runs=851`, `payslips=32271`, `sum(net_pay)=660032304.80`
  - Restored DB (`payroll_verify_restore_test`): `alembic_version=20261207100002`, `payroll_runs=851`, `payslips=32271`, `sum(net_pay)=660032304.80`
  - Result: **EXACT MATCH (0 data loss)**; temporary restore DB and dump file removed after verification.

