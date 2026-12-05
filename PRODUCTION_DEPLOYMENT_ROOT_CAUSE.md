# Production deployment root cause (investigation in progress)

The deployment workflow rebuilt the image and recreated API, worker and beat simultaneously. It did not run a dedicated migration step, check a backup, or require readiness before starting workers. The API entrypoint implicitly ran migrations, but deployment could not distinguish a failed migration, a database at head with missing objects, and a slow startup. Its health loop accepted either local **or** public readiness, so one healthy route could mask the other. Rollback restored an image without checking schema compatibility or readiness.

The production log reports two missing ORM tables, but gives no table names or database revision. The configured local database is at `20261205130000` with zero missing ORM tables/columns. It is not evidence of the production schema. The exact production root cause and table names require read-only inspection on the production connection before a corrective migration can be written.

The configured deployment environment must set the supported `ENVIRONMENT=production` (or `staging`) and `DEBUG=false`. The reported `environment=local` indicates production safety behavior was not enabled for that run. No secret values were printed or changed here.
