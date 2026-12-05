# Leave production rollout gate

**Current verdict: RELEASE BLOCKED. No deploy, production migration or production reconciliation was performed by this remediation.**

- [ ] Specify and approve organization policy eligibility, pro rata, accrual, year and version rules.
- [ ] Implement and test automatic allocation in every employee creation and activation path (L21).
- [ ] Implement a single auditable ledger for leave, FnF and payroll; preview and test reconciliation with explicit tenant scope (L04/L27).
- [ ] Make accrual and rollover retry safe with unique execution records (L22).
- [ ] Verify migrations on fresh and upgraded disposable PostgreSQL databases, including rollback.
- [ ] Pass PostgreSQL concurrency, attendance, Payroll v2, FnF, Celery/Redis and two-tenant security tests.
- [ ] Clear frontend TypeScript and ESLint gates; the Vite bundle alone is insufficient.
- [ ] Complete isolated browser E2E with synthetic users, mobile view, network and database evidence.
- [ ] Review statutory policy treatment independently for relevant jurisdictions.
- [ ] Review dry-run balance preview, compensating adjustment and notification isolation before any authorized production apply.

Once gates pass, deploy the reviewed frontend/backend versions through the normal release process, run migrations separately under authorization, compare read-only balance snapshots, then perform tenant-scoped reconciliation only after explicit review. Do not infer production readiness from the targeted unit tests.
